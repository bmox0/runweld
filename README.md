<h1 align="center">
  <img src="docs/runweld-wordmark.svg" width="280" alt="Runweld">
</h1>

<p align="center"><strong>A deterministic workflow for coding agents, from task to merge.</strong></p>

<p align="center">You describe the change. Runweld tracks who acts next, what they checked and which version you accept.</p>

<p align="center">
  <a href="https://github.com/bmox0/runweld/actions/workflows/ci.yml"><img src="https://github.com/bmox0/runweld/actions/workflows/ci.yml/badge.svg?branch=main" alt="CI on main"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-5c527b" alt="MIT license"></a>
  <img src="https://img.shields.io/badge/python-3.11%2B-3776ab" alt="Python 3.11+">
</p>

<p align="center">
  <a href="#quick-start"><strong>Quick start</strong></a> ·
  <a href="#how-it-works">How it works</a> ·
  <a href="#workflow-stages">Workflow stages</a> ·
  <a href="docs/cli.md">CLI reference</a> ·
  <a href="#examples">Examples</a>
</p>

## Quick start

### 1. Install

Requires macOS or Linux with Bash, Git, `curl`, and Python 3.11+ (`python3`) — zero external Python dependencies.

```sh
curl -fsSL https://raw.githubusercontent.com/bmox0/runweld/main/install.sh | bash
export PATH="$HOME/.local/bin:$PATH"
runweld --version
```

The installer fetches the latest published stable release into `~/.local/lib/runweld/` and links `~/.local/bin/runweld`.
To update later, run `runweld admin update cli`.
From a local Runweld source checkout, run `./scripts/install-runweld`.
[Installation and updates](docs/cli.md#update-the-cli)

### 2. Initialize or clone a factory & onboard a repository (zero repo footprint)

All factories live under a single unified directory (`factories_root`, default `~/.local/state/runweld/factories`, configurable via `runweld factory root <path>` or `$RUNWELD_FACTORIES_DIR`). Create a new factory or clone an existing remote one:

```sh
# Create a new factory under <factories_root>/personal:
runweld factory init personal \
  --primary-provider codex --primary-model gpt-5.4 \
  --secondary-provider codex --secondary-model gpt-5.4-mini

# Or clone an existing factory repo on a new laptop or server:
runweld factory clone work git@github.com:org/work-factory.git
```

Then onboard (or link) any Git checkout with **zero files written inside the target repository** (no `runweld.lock`, no `.runweld/`, no `.gitignore` edits):

```sh
cd ~/src/reports
runweld project onboard --factory personal   # or: runweld project link --factory work
```

- **Tracked in your factory repo (`<factories_root>/<name>/`):** `factory.toml`, `shared/lessons.md`, and `projects/<slug>/{project.toml,AGENTS.md,lessons.md}`.
- **Kept machine-local (`~/.local/state/runweld/`):** `runweld.db` (SQLite WAL), external worktrees (`trees/`), task drafts (`tasks/`), `0600` local test credentials (`local/`), and UI daemon metadata.
- **Kept in the target repo:** only product code and product specs (`docs/spec/`, `CONTEXT.md`, `docs/adr/`).
[Factory setup and onboarding](workflow/run-file/references/project-config.md)

### 3. Run a task

Start a task from the terminal (or ask your coding agent to start one):

```sh
runweld task start report-search --goal "Search reports by title"
```

This creates an isolated branch (`runweld/report-search`), external worktree (`~/.local/state/runweld/trees/personal/reports/report-search`), and task folder (`~/.local/state/runweld/tasks/personal/reports/<date>-report-search/`). Open your coding agent in that worktree and say:

> Run `runweld next` and follow the workflow.

Runweld guides the agent through 9 ordered stages (`grill` → `prototype` → `spec` → `plan` → `build` → `review` → `judge` → `human-gate` → `finish`) and pauses at **3 human checkpoints**:
1. **Spec approval** — confirm *what & why* (`spec.md`) before planning.
2. **Plan approval** — confirm *how*, checks, and executors (`plan.md`, `summary.md`, `run.toml`) to open `build`.
3. **Human gate** — inspect the landed result and accept it before `finish` merges and cleans up.

Monitor or resume from any terminal or fresh agent session:

```sh
runweld ui                  # Start/open the global multi-project dashboard (127.0.0.1:7340)
runweld task list           # List active tasks (project-scoped in repo, global outside)
runweld next report-search  # See current stage and next actions (--details for knowledge + guide)
```
[Start or resume a task](docs/cli.md#start-or-resume-a-task)

## How it works

A factory keeps shared defaults and lessons in Git alongside each project's own settings and agent instructions. Every task follows the same nine-stage workflow in its own worktree. Open Runweld UI with `runweld ui` to see which tasks across your projects need a decision.

![One factory links the Reports and Accounts projects. The CSV export is in Build while passkey sign-in awaits spec approval. Runweld UI shows both tasks.](docs/factory-overview.png)

### From task to merge

You describe a task in your coding agent. Runweld gives it a worktree. While the planner discusses open questions with you, the code researcher traces current behavior and the spec scout checks applicable rules against the request, the code and existing architecture decisions. A question can proceed as soon as the facts it depends on are known.

![Runweld workflow from discovery through spec and plan approval, parallel build and review, human acceptance and merge.](docs/workflow-board.png)

The planner assigns each phase its files, checks and dependencies. The two phases shown can start together when both are ready. Each implementer tests and commits within its own files. As each phase closes, the CLI identifies any phases it unlocks. After the last phase, the coordinator moves on to project checks and independent review.

**Across sessions**, the CLI records approvals, phase commits, check results and verdicts. A fresh coordinator can see which commit the reviewer examined, what evidence is missing and whose decision comes next. Your final acceptance applies to the exact revision you reviewed. [Roles and handoffs](#roles-and-handoffs)

## Workflow stages

Run `runweld help` to see all 7 base commands and 9 ordered stages. During a task, `runweld next` shows the current stage, who owns the next action and what they can do.

[Grill and prototype](#grill-and-prototype) · [Spec and plan](#spec-and-plan) · [Build by phase](#build) · [Review and judge](#review-and-judge) · [Human gate and finish](#human-gate-and-finish)

### Grill and Prototype

![The planner gathers code and spec findings. You settle product decisions and can try a prototype before drafting the spec.](docs/workflow-stages/grill-and-prototype.png)

When a task needs a Grill, the **code researcher** traces the behavior through the repository and brings back file paths, existing interfaces and where the change would fit. The **spec scout** reads the relevant rules in `docs/spec/`, brings back the reason for each, and flags conflicts with the request, the code or an architecture decision record (ADR). For the CSV example, the researcher might find where the page applies its date filter. The scout checks whether the project already defines which rows an export includes. You decide what should happen if the two disagree.

As terms settle, the planner records them in the project glossary, `CONTEXT.md`. When an architectural choice involves a trade-off that would be costly to reverse and hard to understand later, the planner offers to record an ADR. If a design question remains, you can ask a secondary worker for a throwaway prototype before planning. [Grill](workflow/grill/GUIDE.md) · [Glossary and ADRs](workflow/domain-modeling/GUIDE.md)

### Spec and Plan

![Factory defaults and project settings initialize the task’s run.toml. You approve the spec first. Approving the plan, summary and run settings opens Build.](docs/workflow-stages/spec-and-plan.png)

1. **Set the terms of the run.** `runweld task start` creates an external worktree (`~/.local/state/runweld/trees/<factory>/<project>/<id>`), branch (`runweld/<id>`), and editable `<task>/run.toml` initialized from your factory + project config. You settle the model settings, phase and full-project checks, fixtures or accounts needed for verification, and how the branch will be integrated. [Example run file](workflow/run-file/references/example.run.toml)
2. **Author and approve the OpenSpec (`spec`).** Before planning *how* to build, write `<task>/spec.md` with lasting rules to add (`+`), change (`~`), or remove (`-`) and numbered **Done** cases, validate it with `runweld spec check`, and approve it with `runweld spec approve` (or `--none` if no lasting rules change).
3. **Compile and approve the plan (`plan`).** Write `<task>/plan.md` assigning each phase its files, checks, and dependencies. Run `runweld plan compile` and `runweld plan review` to inspect the summary alongside `plan.md` and `<task>/run.toml`. Approving with `runweld plan approve` binds all three and the approved spec digest into one revision hash, freezes `run.toml`, and opens `build`. Use `runweld task handoff` optionally to write resume coordinates (`native`, `manual`, or `local`).

For example, the keyboard-shortcuts spec adds `settings#taken-blocks`. It gives the reason a duplicate binding must be rejected and links the rule to Done case 2. That case tells the verifier to record an occupied shortcut, check that the UI names the conflicting action and confirm that Save is disabled. [Worked plan and spec](workflow/plan/references/example.md)

### Build

![Implementers work on ready phases in parallel. Runweld checks each phase report against Git before closing the phase.](docs/workflow-stages/build.png)

The coordinator starts a secondary implementer for each phase whose dependencies are met. They share the task worktree and write within their assigned files.

Each implementer follows **test-driven development (TDD)**. They write one test where the behavior is observable, run it to see the expected failure, make it pass, then run neighboring tests and the phase’s configured checks. A test covering a Done case cited by a spec rule carries that rule’s ID. [TDD cycle](workflow/tdd/GUIDE.md)

Before closing a phase, `runweld build phase done` checks the report against Git. The reported commits must be on the task branch after its base and touch only paths assigned or granted to the phase. Those paths must be clean, and the report must give an outcome for each configured check.

### Review and Judge

![Project checks, code review and applicable end-to-end cases supply evidence for fixes and the judge’s verdict.](docs/workflow-stages/review-and-judge.png)

After all build phases close, `runweld review start` applies the approved spec changes to `docs/spec/` on the task branch and opens a review cycle. At a normal gate, the coordinator runs the full project checks alongside code review and end-to-end verification, and records check outcomes with `runweld review checks record`.

| Subagent | Assignment | Evidence |
| --- | --- | --- |
| **Code reviewer · primary** | Read the diff against the approved plan, project conventions and applicable spec rules. | Findings and an explicit completion record for the commit range, even when the reviewer finds nothing. After a fix, `runweld` uses the recorded coverage to determine which range needs review. |
| **End-to-end verifier · secondary** | In parallel with review, drive the assigned Done cases against the running system through the browser, simulator, HTTP or CLI. | A result for each case at the tested commit, with a capture or command output. A case the environment prevents the worker from reaching records why. |

At a small gate, full checks and the first code review still run. All Done cases go into your manual guide. Failed checks, defects and failed cases go to a fresh implementer on one fix list (`runweld review fix`). The coordinator then runs the checks again and assigns targeted rechecks. [Verification levels and fixes](workflow/build/references/gate.md)

A **fresh primary judge** reads the plan, findings and evidence. It can send a missing result back to the reviewer or verifier, request a round of changes, or ask you to resolve a product question. Runweld limits the number of consecutive rounds the judge can order. The review page shows why the rounds stopped and which findings remain open. When the branch is ready for human review, an agent prepares the commits and writes a walkthrough for each. [Judge](workflow/build/references/judge.md)

### Human gate and Finish

![You review the landed revision and accept it or request another round. The approved finish mode selects a local merge or a pull or merge request.](docs/workflow-stages/human-gate-and-finish.png)

The build coordinator sends a guide in your conversation language with the exact worktree, URL or artifact to open. It lists each manual case as an action and expected result, plus any outstanding decision and what you would defer by accepting. For a CSV export, you can try an empty date range and decide whether a hang on exports over 10,000 rows needs a fix before merge. [Example review guide](workflow/build/references/example.guide.md)

The page also lists decisions agents recorded during implementation, why they chose each option and what it would cost if they were wrong. You can request a round and receive a new guide after the fixes, rechecks and fresh verdict.

Your acceptance (`runweld human-gate accept`) applies to that page and its landed commit. For a local merge, `runweld finish apply` checks that the worktree is clean and the branch tip matches the accepted commit, then merges on your instruction. For a pull or merge request, the coordinator pushes the branch, opens the request, and records its URL with `runweld finish link`. After it merges, `runweld finish confirm` records completion. Both paths clean up according to the run settings and preserve unknown ignored files.

## Roles and handoffs

Run `runweld next --details` to read the verbatim instructions for the current stage, or `runweld help guide <topic>` / `runweld help role <role>` to inspect any guide directly. One task runs cleanly in a single session (or via the Runweld engine/UI), dispatching clean-context workers for implementation, review, verification, and judgment. Optional resume coordinates can be printed or recorded via `runweld task handoff`. [Session handoff](references/SESSIONS.md)

The planning session and build coordinator use **primary** for decisions that affect the whole change. **Secondary** workers get a bounded assignment, such as tracing a code path, implementing one phase or rerunning a failed case. A fresh primary model handles the first review and every judge verdict. Use `runweld admin executor show` for checkout defaults or `runweld admin executor show <TASK_ID>` for a task's recorded roles.

![The primary planner and coordinator assign work. Secondary workers handle research, implementation and verification. The first reviewer and every judge use primary. Runweld records the task state for handoff.](docs/workflow-stages/roles-and-handoffs.png)

### What survives a handoff

`runweld task start` records the branch, external worktree, and workflow release in the machine-local SQLite WAL database (`~/.local/state/runweld/runweld.db`). The spec, plan, summary, `run.toml`, briefs, and evidence stay together in a dated task directory under `~/.local/state/runweld/tasks/<factory>/<project>/<date>-<id>/`. The CLI uses those records to render the review page, serve the global `runweld ui` daemon, and issue the next worker’s brief. The directory survives removal of the worktree.

If a session closes during a full test run, the next coordinator can ask `runweld` about that run. While its test processes are alive, `runweld` tells the coordinator to wait. Once they stop, it can retry the interrupted check or reuse a completed result from the same cycle for the same commit and check commands. If it cannot determine whether the original processes are still running, it asks for that fact before starting another run.

Run `runweld next` in the worktree to see the next action and its owner. For automation, add `--json`. The result distinguishes a command to run, work to assign, a decision to request and a reason to wait. [CLI actions](docs/cli.md#workflow-actions)

## Features

| Feature | What you get |
| --- | --- |
| **Zero-footprint target repos** | Target repos never get `runweld.lock`, `.runweld/`, or `.gitignore` edits. Project configs, `AGENTS.md`, and `lessons.md` live in your own git-backed factory repo(s). |
| **Isolated external tasks** | Each task has a branch (`runweld/<id>`), external worktree, per-task `run.toml`, SQLite WAL state, and artifact directory. A project can also allocate a port and data directory per task. |
| **Versioned product rules (OpenSpec)** | Each task authors and approves `<task>/spec.md` before planning. Approved changes apply to `docs/spec/` during `review` and travel with the code for the next task’s spec scout. |
| **Parallel builds** | The planner assigns files and dependencies to each phase. If two phases claim overlapping paths, `runweld` requires a dependency between them. Independent phases can start together. |
| **Global desktop dashboard daemon** | `runweld ui` runs a single loopback-only (`127.0.0.1:7340`) Runweld UI daemon across all factories and projects with a global Needs Human banner, 9-stage pipeline, task artifacts, and interactive SVG Phase DAG. |
| **Verification follows the diff** | A small gate includes full project checks and code review. If the diff reaches beyond the paths assigned or granted to the phases, `runweld` raises the gate to normal. The coordinator then dispatches a verifier for the applicable end-to-end cases. Generated changes under `docs/spec/` are exempt. |
| **Reviewable commits** | Before reorganizing the working commits, `runweld judge land` creates a backup branch. It compares the resulting Git tree with the checked tree. If a commit hook changes a file, the judge can restore the backup or keep the difference with a reason that appears on the review page. |

## Examples

### Start and resume a task from the terminal

```console
$ runweld task start export-csv --goal "Export filtered reports as CSV"
[…]
  worktree: /Users/alex/.local/state/runweld/trees/personal/reports/export-csv
  task dir: /Users/alex/.local/state/runweld/tasks/personal/reports/2026-12-01-export-csv
  run file: /Users/alex/.local/state/runweld/tasks/personal/reports/2026-12-01-export-csv/run.toml
[…]
Next: run `runweld next export-csv`
```

Open your coding agent in the printed worktree and ask it to plan the export. From anywhere, list tasks, resume by ID, or open the global dashboard:

```sh
runweld task list                 # List active tasks (project-scoped in repo, global outside)
runweld next export-csv           # Show this task's stage and next actions
runweld ui open export-csv        # Open Runweld UI on this task
```

### Read a plan or review guide

- **Keyboard shortcuts.** Open the full plan to see why the Settings panel and live rebinding can be built in parallel. [Full plan](workflow/plan/references/example.md)
- [CSV export review guide](workflow/build/references/example.guide.md) — see what to download, what to expect for an empty date range and how an unresolved defect appears for your decision.
- [Project configuration](workflow/run-file/references/project-config.md) — initialize from a script and configure per-task setup.
- [CLI reference](docs/cli.md) — update or repair a release, or read the next actions as JSON.
