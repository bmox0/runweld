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

### Set up a checkout

Open your project's Git checkout in your coding agent and ask:

> Set up Runweld in this checkout. If it isn't installed, use the installation instructions below. Run `runweld next` and preview onboarding. Show me the project checks and their sources. Ask me to confirm both executors and settle anything the repo leaves unclear before saving. Then show me what changed and what belongs in Git.

Each checkout confirms its own primary and secondary executor, even if you
have personal defaults. Keep `.runweld/` local. Commit `runweld.lock`,
`AGENTS.md`, and `.gitignore` so teammates can onboard after cloning.
[Checkout configuration](workflow/run-file/references/project-config.md)

### Install

On macOS or Linux, use Bash, Git, curl and Python 3.11+ (`python3`) to install the
latest published stable release. This resolves the release tag to a commit
before running the installer from that commit.

<details>
<summary>Show the installation command</summary>

```sh
bash <<'RUNWELD_INSTALL' && export PATH="$HOME/.local/bin:$PATH"
set -euo pipefail
repo=https://github.com/bmox0/runweld
upstream="$repo.git"
latest=$(curl -fsSL -o /dev/null -w '%{url_effective}' "$repo/releases/latest")
tag=${latest##*/}
[[ "$latest" == "$repo/releases/tag/$tag" && "$tag" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]] ||
  { echo "Cannot find a published stable Runweld release" >&2; exit 1; }
ref="refs/tags/$tag"
revision=$(git ls-remote --exit-code "$upstream" "$ref" "$ref^{}" |
  awk -v ref="$ref" '$2 == ref {tag = $1} $2 == ref "^{}" {peeled = $1} END {print (peeled ? peeled : tag)}')
[[ "$revision" =~ ^[0-9a-f]{40}$ ]] || { echo "Cannot resolve $tag to a Git commit" >&2; exit 1; }
checkout=$(mktemp -d)
trap 'rm -rf -- "$checkout"' EXIT
git -C "$checkout" init -q
git -C "$checkout" fetch -q --depth 1 --no-tags "$upstream" "$revision"
[[ "$(git -C "$checkout" rev-parse 'FETCH_HEAD^{commit}')" == "$revision" ]] || { echo "Fetched a different commit than $revision" >&2; exit 1; }
git -C "$checkout" -c core.autocrlf=false checkout -q --detach "$revision"
[[ "$(cat "$checkout/VERSION")" == "${tag#v}" ]] || { echo "$tag does not match VERSION" >&2; exit 1; }
"$checkout/scripts/install-runweld"
RUNWELD_INSTALL
```

</details>

To install the source in a Runweld checkout, run `./scripts/install-runweld` there.
Use `runweld admin update cli` for the latest published stable release and
`runweld admin update project` to select an installed build for new tasks.
[Installation and updates](docs/cli.md#update-the-cli)

### Start or resume a task

> Use Runweld to add report search by title. Start a task called `report-search` and show me the spec, plan, and checks for approval before building.

In Runweld v8, each task moves through 9 ordered stages: approve the OpenSpec (`spec.md`) before planning, then approve `plan.md`, `summary.md`, and `<task>/run.toml` together to open `build`. When the landed result is ready, review and accept it at `human-gate` before finishing the task.

To resume, ask a fresh agent to run `runweld next` in the task worktree, or
`runweld next report-search` in the project checkout. It can see who acts next
and what they need. Add `--details` for verbatim stage instructions and paths,
or launch `runweld ui` to inspect tasks and the phase DAG in a local browser dashboard.
[Start or resume a task](docs/cli.md#start-or-resume-a-task)

## How it works

You describe a task in your coding agent. Runweld gives it a worktree. While the planner discusses open questions with you, the code researcher traces current behavior and the spec scout checks applicable rules against the request, the code and existing architecture decisions. A question can proceed as soon as the facts it depends on are known.

![Runweld workflow from task intake to acceptance, with parallel build phases and CLI responsibilities at each stage.](docs/workflow-board.png)

The planner assigns each phase its files, checks and dependencies. The two phases shown can start together when both are ready. Each implementer tests and commits within its own files. As each phase closes, the CLI identifies any phases it unlocks. After the last phase, the coordinator moves on to project checks and independent review.

**Across sessions**, the CLI records approvals, phase commits, check results and verdicts. A fresh coordinator can see which commit the reviewer examined, what evidence is missing and whose decision comes next. Your final acceptance applies to the exact revision you reviewed. [Roles and handoffs](#roles-and-handoffs)

## Workflow stages

Run `runweld help` to see all 6 base commands and 9 ordered stages. During a task, `runweld next` shows the current stage, who owns the next action and what they can do.

[Grill and prototype](#grill-and-prototype) · [Spec and plan](#spec-and-plan) · [Build by phase](#build) · [Review and judge](#review-and-judge) · [Human gate and finish](#human-gate-and-finish)

### Grill and Prototype

```mermaid
flowchart TD
    task(["Task"]) --> plan["Planner"]:::primary
    plan -->|"Trace behavior"| code["Code researcher"]:::secondary
    plan -->|"Find rules"| scout["Spec scout"]:::secondary
    rules[("Project docs and specs<br/>Glossary and ADRs")]:::cli -.-> scout
    code -->|"Code paths"| grill["Planning discussion"]:::primary
    scout -->|"Rules and conflicts"| grill
    grill -->|"Product choices"| decision["Product decisions"]:::human
    decision -->|"Settled term"| glossary["CONTEXT.md"]
    decision -.->|"Design trade-off"| adr["Proposed ADR"]
    decision -.->|"Try a design"| proto["Prototype worker"]:::secondary
    proto -->|"Chosen variant"| draft(["Draft run and plan"])
    decision -->|"Ready to plan"| draft
    classDef primary fill:#e5eaff,stroke:#596eb0,color:#182951
    classDef secondary fill:#d6f3ee,stroke:#428478,color:#113c36
    classDef cli fill:#e6ebf1,stroke:#667588,color:#1c2b3a
    classDef human fill:#fff0cf,stroke:#a27625,color:#4d3613
```

When a task needs a Grill, the **code researcher** traces the behavior through the repository and brings back file paths, existing interfaces and where the change would fit. The **spec scout** reads the relevant rules in `docs/spec/`, brings back the reason for each, and flags conflicts with the request, the code or an architecture decision record (ADR). For the CSV example, the researcher might find where the page applies its date filter. The scout checks whether the project already defines which rows an export includes. You decide what should happen if the two disagree.

As terms settle, the planner records them in the project glossary, `CONTEXT.md`. When an architectural choice involves a trade-off that would be costly to reverse and hard to understand later, the planner offers to record an ADR. If a design question remains, you can ask a secondary worker for a throwaway prototype before planning. [Grill](workflow/grill/GUIDE.md) · [Glossary and ADRs](workflow/domain-modeling/GUIDE.md)

### Spec and Plan

```mermaid
flowchart TD
    config[("Project defaults")]:::cli --> run["Task run.toml"]:::cli
    decisions["Product decisions"] --> spec["Spec draft (spec.md)"]:::primary
    spec --> specCheck{"runweld spec check"}:::cli
    base[("Base spec")]:::cli --> specCheck
    specCheck -->|"Valid"| specApprove["Approve spec (what & why)"]:::human
    specApprove --> plan["Plan draft (plan.md)"]:::primary
    run -->|"Checks and limits"| plan
    plan --> compile["runweld plan compile"]:::cli
    compile --> review["runweld plan review"]:::cli
    review --> approve["Approve plan + summary + run.toml"]:::human
    approve -->|"Opens build"| coord["Build coordinator"]:::primary
    classDef primary fill:#e5eaff,stroke:#596eb0,color:#182951
    classDef cli fill:#e6ebf1,stroke:#667588,color:#1c2b3a
    classDef human fill:#fff0cf,stroke:#a27625,color:#4d3613
```

1. **Set the terms of the run.** `runweld task start` creates an isolated worktree (`.runweld/trees/<id>`), branch (`runweld/<id>`), and editable `<task>/run.toml` initialized from `.runweld/config.toml`. You settle the model settings, phase and full-project checks, fixtures or accounts needed for verification, and how the branch will be integrated. [Example run file](workflow/run-file/references/example.run.toml)
2. **Author and approve the OpenSpec (`spec`).** Before planning *how* to build, write `<task>/spec.md` with lasting rules to add (`+`), change (`~`), or remove (`-`) and numbered **Done** cases, validate it with `runweld spec check`, and approve it with `runweld spec approve` (or `--none` if no lasting rules change).
3. **Compile, approve and hand off the plan (`plan`).** Write `<task>/plan.md` assigning each phase its files, checks, and dependencies. Run `runweld plan compile` and `runweld plan review` to inspect the summary alongside `plan.md` and `<task>/run.toml`. Approving with `runweld plan approve` binds all three into one revision hash, freezes `run.toml`, and opens `build`. Use `runweld task handoff` to record a separate build session (`herdr`, `native`, `manual`, or `local`).

For example, the keyboard-shortcuts spec adds `settings#taken-blocks`. It gives the reason a duplicate binding must be rejected and links the rule to Done case 2. That case tells the verifier to record an occupied shortcut, check that the UI names the conflicting action and confirm that Save is disabled. [Worked plan and spec](workflow/plan/references/example.md)

### Build

```mermaid
flowchart TD
    coord["Build coordinator"]:::primary -->|Read task state| ready["Ready phases in the approved graph"]:::cli
    ready -->|Phase brief| a["Phase 1 implementer"]:::secondary
    ready -->|Phase brief| b["Phase 2 implementer"]:::secondary
    a --> reportA["TDD, phase checks,<br/>commits and report"]
    b --> reportB["TDD, phase checks,<br/>commits and report"]
    reportA --> done{"runweld build phase done"}:::cli
    reportB --> done
    done -->|Missing evidence| repair["Implementer completes its report"]:::secondary
    repair --> done
    done -->|Dependencies met| ready
    done -->|All phases closed| review(["Start review stage"]):::cli
    classDef primary fill:#e5eaff,stroke:#596eb0,color:#182951
    classDef secondary fill:#d6f3ee,stroke:#428478,color:#113c36
    classDef cli fill:#e6ebf1,stroke:#667588,color:#1c2b3a
```

The coordinator starts a secondary implementer for each phase whose dependencies are met. They share the task worktree and write within their assigned files.

Each implementer follows **test-driven development (TDD)**. They write one test where the behavior is observable, run it to see the expected failure, make it pass, then run neighboring tests and the phase’s configured checks. A test covering a Done case cited by a spec rule carries that rule’s ID. [TDD cycle](workflow/tdd/GUIDE.md)

Before closing a phase, `runweld build phase done` checks the report against Git. The reported commits must be on the task branch after its base and touch only paths assigned or granted to the phase. Those paths must be clean, and the report must give an outcome for each configured check.

### Review and Judge

```mermaid
flowchart TD
    gate(["Spec apply + full checks"]):::cli --> review["Independent reviewer"]:::primary
    gate -.->|"Small gate"| manual["Manual Done cases"]:::human
    gate -->|"Normal gate"| verify["E2E verifier"]:::secondary
    gate -->|"Check outcomes"| evidence["Gate record"]:::cli
    review -->|"Findings + range"| evidence
    verify -->|"Result + capture"| evidence
    evidence -->|"Failures to fix"| fix["Fresh implementer"]:::secondary
    fix -->|"Fix commits"| recheck["Checks and rechecks"]:::cli
    recheck -->|"Updated evidence"| evidence
    evidence -->|"Gate evidence"| judge["Fresh judge"]:::primary
    judge -.->|"Evidence owed"| assigned["Reviewer or verifier"]
    assigned -->|"Missing result"| evidence
    judge -->|"Pass"| land(["runweld judge land"]):::cli
    classDef human fill:#fff0cf,stroke:#a27625,color:#4d3613
    classDef primary fill:#e5eaff,stroke:#596eb0,color:#182951
    classDef secondary fill:#d6f3ee,stroke:#428478,color:#113c36
    classDef cli fill:#e6ebf1,stroke:#667588,color:#1c2b3a
```

When all build phases finish, `runweld review start` opens `review`, `runweld spec apply` writes the approved spec changes to `docs/spec/` in the task branch, and the full project checks run (`runweld review checks record`). The coordinator then assigns two distinct jobs at a normal gate.

| Subagent | Assignment | Evidence |
| --- | --- | --- |
| **Code reviewer · primary** | Read the diff against the approved plan, project conventions and applicable spec rules. | Findings and an explicit completion record for the commit range, even when the reviewer finds nothing. After a fix, `runweld` uses the recorded coverage to determine which range needs review. |
| **End-to-end verifier · secondary** | In parallel with review, drive the assigned Done cases against the running system through the browser, simulator, HTTP or CLI. | A result for each case at the tested commit, with a capture or command output. A case the environment prevents the worker from reaching records why. |

At a small gate, full checks and the first code review still run. All Done cases go into your manual guide. Failed checks, defects and failed cases go to a fresh implementer on one fix list (`runweld review fix`). The coordinator then runs the checks again and assigns targeted rechecks. [Verification levels and fixes](workflow/build/references/gate.md)

A **fresh primary judge** reads the plan, findings and evidence. It can send a missing result back to the reviewer or verifier, request a round of changes, or ask you to resolve a product question. If successive rounds keep producing as many new issues, or a previously fixed check fails again, `runweld` can stop further rounds. The review page shows why the rounds stopped and which findings remain open. When the branch is ready for human review, the judge prepares the commits and writes a walkthrough for each. [Judge](workflow/build/references/judge.md)

### Human gate and Finish

```mermaid
flowchart TD
    judge["Fresh judge"]:::primary -->|"Pass"| land["runweld judge land"]:::cli
    land -->|"Commit walkthroughs"| guide["runweld human-gate page write"]:::primary
    guide -->|"Build + manual cases"| human{"Human review"}:::human
    human -->|"Request a round"| round["Round implementer"]:::secondary
    judge -->|"Order a round"| round
    round -->|"New commits"| check["Recheck round"]:::cli
    check -->|"Current evidence"| judge
    judge -->|"Product question"| answer["Product decision"]:::human
    answer -->|"Answer"| judge
    human -->|"Accept page"| accept["runweld human-gate accept"]:::cli
    accept -->|"Finish instruction"| finish{"runweld finish"}:::cli
    finish -->|"ff-only or no-ff"| local(["Local merge"])
    finish -->|"Merge request"| mr(["Open merge request"])
    classDef primary fill:#e5eaff,stroke:#596eb0,color:#182951
    classDef secondary fill:#d6f3ee,stroke:#428478,color:#113c36
    classDef cli fill:#e6ebf1,stroke:#667588,color:#1c2b3a
    classDef human fill:#fff0cf,stroke:#a27625,color:#4d3613
```

The build coordinator sends a guide in your conversation language with the exact worktree, URL or artifact to open. It lists each manual case as an action and expected result, plus any outstanding decision and what you would defer by accepting. For a CSV export, you can try an empty date range and decide whether a hang on exports over 10,000 rows needs a fix before merge. [Example review guide](workflow/build/references/example.guide.md)

The page also lists decisions agents recorded during implementation, why they chose each option and what it would cost if they were wrong. You can request a round and receive a new guide after the fixes, rechecks and fresh verdict.

Your acceptance (`runweld human-gate accept`) applies to that page and its landed commit. On your instruction, `runweld finish apply` checks the branch tip, verdict, evidence and acceptance again before merging locally or opening a merge request, and `runweld finish cleanup` auto-cleans disposable caches and removes the worktree, recorded backups, and merged branch per `[finish]` config while preserving unknown ignored files. If someone adds a commit after you accept, the revised build goes through review and acceptance again.

## Roles and handoffs

Run `runweld next --details` to read the verbatim instructions for the current stage, or `runweld help guide <topic>` / `runweld help role <role>` to inspect any guide directly. Your agent client runs shell commands and dispatches workers with the model and effort named in their briefs. You can use a native agent session, a separate `herdr` tab, or a manual handoff recorded via `runweld task handoff`. Each uses the same CLI, project checks and task state. [Session handoff](references/SESSIONS.md)

The planning session and build coordinator use **primary** for decisions that affect the whole change. **Secondary** workers get a bounded assignment, such as tracing a code path, implementing one phase or rerunning a failed case. A fresh primary model handles the first review and every judge verdict. Use `runweld admin executor show` for checkout defaults or `runweld admin executor show <TASK_ID>` for a task's recorded roles.

```mermaid
flowchart TD
    task(["Task"]) -->|"New task worktree"| planner["Planning session"]:::primary
    planner -->|"Trace code"| code["Code researcher"]:::secondary
    planner -->|"Read rules"| scout["Spec scout"]:::secondary
    planner -->|"Approved build"| coord["Build coordinator"]:::primary
    coord -->|"Ready phases"| implement["Implementers"]:::secondary
    coord -->|"Diff and spec"| review["Code reviewer"]:::primary
    coord -->|"Done cases"| verify["E2E verifier"]:::secondary
    coord -->|"Gate evidence"| judge["Judge"]:::primary
    planner -.->|"Record approvals"| cli["runweld CLI"]:::cli
    coord -.->|"Advance run"| cli
    cli -->|"Save transition"| records[("Task state")]:::cli
    records -.->|"Next action and owner"| coord
    classDef secondary fill:#d6f3ee,stroke:#428478,color:#113c36
    classDef primary fill:#e5eaff,stroke:#596eb0,color:#182951
    classDef cli fill:#e6ebf1,stroke:#667588,color:#1c2b3a
```

### What survives a handoff

`runweld task start` records the branch, worktree (`.runweld/trees/<id>`), and workflow release. The spec, plan, summary, `run.toml`, `state.json`, briefs, and evidence stay together in a dated task directory under `.runweld/tasks/<date>-<id>/`. The CLI uses those records to render the review page, serve `runweld ui`, and issue the next worker’s brief. The directory survives removal of the worktree.

If a session closes during a full test run, the next coordinator can ask `runweld` about that run. While its test processes are alive, `runweld` tells the coordinator to wait. Once they stop, it can retry the interrupted check or reuse a completed result from the same cycle for the same commit and check commands. If it cannot determine whether the original processes are still running, it asks for that fact before starting another run.

Run `runweld next` in the worktree to see the next action and its owner. For automation, add `--json`. The result distinguishes a command to run, work to assign, a decision to request and a reason to wait. [CLI actions](docs/cli.md#workflow-actions)

## Features

| Feature | What you get |
| --- | --- |
| **Isolated tasks** | Each task has a branch (`runweld/<id>`), worktree (`.runweld/trees/<id>`), per-task `run.toml`, and artifact directory (`.runweld/tasks/<date>-<id>`). A project can also allocate a port and data directory per task. |
| **Versioned product rules (OpenSpec)** | Each task authors and approves `<task>/spec.md` before planning. Approved changes apply to `docs/spec/` during `review` and travel with the code for the next task’s spec scout. |
| **Parallel builds** | The planner assigns files and dependencies to each phase. If two phases claim overlapping paths, `runweld` requires a dependency between them. Independent phases can start together. |
| **Local desktop dashboard** | `runweld ui` starts a loopback-only (`127.0.0.1`) read-only Cockpit UI showing tasks grouped by status, the 9-stage pipeline, task artifacts (including `run.toml`), and an interactive SVG Phase DAG with ETag/304 live polling. |
| **Verification follows the diff** | A small gate includes full project checks and code review. If the diff reaches beyond the paths assigned or granted to the phases, `runweld` raises the gate to normal. The coordinator then dispatches a verifier for the applicable end-to-end cases. Generated changes under `docs/spec/` are exempt. |
| **Reviewable commits** | Before reorganizing the working commits, `runweld judge land` creates a backup branch. It compares the resulting Git tree with the checked tree. If a commit hook changes a file, the judge can restore the backup or keep the difference with a reason that appears on the review page. |
| **Pinned workflow releases** | The project lock (`runweld.lock`) selects the engine and instructions for new tasks. An existing run keeps its release when a teammate updates the project. |

## Examples

### Start and resume a task from the terminal

```console
$ runweld task start export-csv --goal "Export filtered reports as CSV"
[…]
Tree: /Users/alex/src/reports/.runweld/trees/export-csv
Task: /Users/alex/src/reports/.runweld/tasks/2026-12-01-export-csv
Run config: /Users/alex/src/reports/.runweld/tasks/2026-12-01-export-csv/run.toml
[…]
Next actions:
  [ask]   Decide whether to grill or skip for export-csv
```

Open your coding agent in the printed `Tree` and ask it to plan the export. From the project, list tasks, resume by ID, or open the local dashboard:

```sh
runweld task list                 # List active tasks in the project
runweld next export-csv           # Show this task's stage and next actions
runweld ui export-csv             # Open the read-only local Cockpit dashboard
```

### Read a plan or review guide

- **Keyboard shortcuts.** Open the full plan to see why the Settings panel and live rebinding can be built in parallel. [Full plan](workflow/plan/references/example.md)
- [CSV export review guide](workflow/build/references/example.guide.md) — see what to download, what to expect for an empty date range and how an unresolved defect appears for your decision.
- [Project configuration](workflow/run-file/references/project-config.md) — initialize from a script and configure per-task setup.
- [CLI reference](docs/cli.md) — update or repair a release, or read the next actions as JSON.
