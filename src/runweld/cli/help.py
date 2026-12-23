"""Uniform help system (`runweld help <path>` == `runweld <path> --help`, plus guides & roles)."""

from __future__ import annotations

import argparse
from typing import Any

from runweld import __version__
from runweld.errors import RunweldError
from runweld.guides.loader import (
    ROLE_GUIDES,
    STAGE_GUIDES,
    TOPIC_GUIDES,
    load_role_guide,
    load_topic_guide,
)
from runweld.state.schema import STAGES

ROOT_HELP = """Runweld CLI {version} — Global Factory & stage-first workflow for parallel AI agents

Usage:
  runweld <command> [subcommand...] [args...]
  runweld help [command [subcommand...]]

Start here:
  runweld next [TASK_ID] [-p PROJECT] [--details] [--json]   See current stage, actions, and instructions
  Autonomous execution requires running local herdr-core (hc), auto-started on clean runs when installed. See `runweld help guide install`.
  The execution daemon starts automatically. Check `runweld daemon status` for pending notifications.

Base commands (18):
  help         Terminal help, workflow guides (`help guide`), agent roles (`help role`), `help agents`
  factory      Manage git-backed factory knowledge repos (`root`, `init`, `clone`, `add`, `list`, `show`, `remove`)
  project      Onboard, link, and inspect projects (`onboard`, `link`, `unlink`, `list`, `show`, `schema`, `validate`, `secrets`, `lesson`)
  next         Route to what is due next (single source of truth; `--details --json` includes durable context)
  task         Manage tasks (`start [--profile NAME]`, `list`, `status`, `setup`, `path`, `config show|check|select|reset`, `executors`, `cancel`)
  profile      Manage named executor profiles in `factory.toml` (`list`, `add`, `use`)
  ui           Read-only multi-project observatory (`ui [start|stop|status|serve|open]`)
  daemon       Start, stop, or inspect the local execution coordinator (`start|stop|status`)
  resources    Inspect or configure local agent and check limits (`show|set`)
  run          Autonomously drive preparation (`--prep`, `--message`), `plan` drafting, and `build -> review -> judge -> land` (supports `--detach`)
  stop         Stop one task's run and workers until explicitly resumed
  tools        Probe, inspect models, and test installed CLI runners (`check`, `models <provider>`, `test <provider>`)
  skills       Install, inspect, or remove the global `/runweld` agent skill (`install`, `status`, `uninstall`)
  approve      Approve the current stage checkpoint (`clarify|prototype|plan|human-gate`) with durable handoff
  skip         Skip the optional prototype
  handoff      Write durable `<task>/handoff.md` from task state (or custom `--text`/`--file`)
  prune        Prune expired ephemeral task files (`briefs/` and `logs/`)
  update       Update the installed Runweld CLI, refresh managed skills, and restart running daemons

Workflow stages (8, strictly ordered by State Machine):
  clarify      Stage 1: feature interview (`start|save|done --by --words|guide`) or bug repro (`bug start|save|done --by --words|guide`)
  prototype    Stage 2: optional prototype (`start|save|done --by --words|skip --by --words|guide`)
  plan         Stage 3: spec & plan Iron Gate #1 (`start|import|compile|review|approve|base|guide`; plus `spec list|show|start|check|apply|guide`)
  build        Stage 4: phases & rounds (`start|phase|owner|grant|decision|round|guide`)
  review       Stage 5: integrated checks, code review, step evidence, and fixes (`start|checks record|brief|finding|complete|verify|fix|guide`)
  judge        Stage 6: fresh judge & hybrid land (`brief|answer|verdict|land|guide`)
  human-gate   Stage 7: human review (`page write|show`, `note add|edit|drop`, `accept`, `guide`)
  finish       Stage 8: merge / PR & cleanup (`apply|link|confirm|cleanup|report|guide`)

Examples:
  runweld skills install
  runweld factory root
  runweld factory init personal
  runweld profile add gpt --factory personal --primary gpt-6.3-astra --primary-provider codex --primary-effort high --secondary gpt-6.2-sol --secondary-provider codex --secondary-effort high
  runweld factory clone work git@github.com:org/work-factory.git
  runweld project onboard --factory personal --profile gpt
  runweld project link --factory work
  runweld tools models codex
  runweld profile list
  runweld profile use gpt --project
  runweld task start report-search --goal "Find reports by title" --profile gpt
  runweld next report-search --details
  runweld task executors report-search
  runweld clarify start report-search
  runweld clarify save report-search --result "Search report titles"
  runweld approve report-search --by "Alex" --words "Search titles only"
  runweld skip report-search --by "Alex" --words "Skip the prototype" --detach
  runweld stop report-search
  runweld daemon status
  runweld ui
  runweld help guide install
  runweld help plan approve
"""

AGENT_HELP = """# Runweld Agent Guide

1. The global `/runweld` (`$runweld`) skill is the orchestration layer on top of the `runweld` CLI. Always start or resume with `runweld next [TASK_ID] [--details] [--json]` — it is the single source of truth for stage, allowed actions, durable context (`handoff.md`, discovery Q&A, decisions, notes, `active_workers`, `dashboard_url`), and verbatim stage instructions.
   - Distinguish read-only questions (status, blockers, "can we continue?", "what happens if...?", architecture questions) from mutating actions: read-only queries never mutate state, start runs, clear blockers, or launch `runweld ui`.
   - Resolve tasks without requiring IDs: check explicit target -> current task worktree -> current project (`next --json`, `task list --json`, checking `--all` if none active) -> `--all-projects` when global. Match by goal, stage, state, and `last_activity_at` / `updated_at` / `created_at`; ask to disambiguate when 2+ tasks match, and check for duplicates before `task start`.
   - Treat an explicit unambiguous request (e.g. stopping a named task) as authorization; never treat generic "continue" as consent for `--clear-blocker`, `--grant-round`, or approving an unreviewed revision. Re-check live state before significant transitions.
   - Before dispatch, inspect `executor_selection` in `runweld next [TASK_ID] --json`. Honor an explicit task choice, then the project's profile. If pending, use the sole option whose reported `provider` matches the calling chat's known provider and whose `problems` list is empty. Ask once when choices are mixed, ambiguous, or the provider is unknown and there is no reliable match. Use returned commands for task selection. Preset names are labels. Keep the calling chat's own model and provider.
   - Choosing a profile authorizes its assignments. Read `runweld task executors [TASK_ID]` and show each role's provider, exact model, and effort, including Reviewer Full and Delta and any overrides, before dispatch. For manual edits, show the diff and get the owner's deliberate choice with `runweld task config select <id> --revision <rev>` or approval of the reviewed plan revision.
2. Three-layer storage model (zero target-repo footprint — no `.runweld/`, no lockfiles, and no `.gitignore` edits):
   - **CLI engine (`runweld`)**: installed program only; never stores user factory configs. Install the global `/runweld` skill into client home directories via `runweld skills install`.
   - **Machine-local runtime (`$RUNWELD_STATE_DIR`, default `~/.local/state/runweld`)**: SQLite WAL `runweld.db`, isolated task worktrees (`trees/`), local run history (`tasks/`), `0600` test credentials (`local/`), and separate execution and UI daemon metadata. Machine-specific and never committed to Git.
   - **Unified portable factories (`factories_root`, default `~/.local/state/runweld/factories` or `$RUNWELD_FACTORIES_DIR`)**: each factory lives in `<factories_root>/<name>/` with `factory.toml`, `shared/lessons.md`, and `projects/<slug>/{{project.toml,AGENTS.md,knowledge.md,lessons.md}}` (portable across laptops and servers, zero machine-local paths).
   - Product specs (`docs/spec/`), `CONTEXT.md`, and ADRs stay inside the target repository with the code.
3. Installing or setting up a factory & onboarding projects (`runweld help guide install` / `runweld help guide factory`):
   - When the human asks to "install/set up a factory" on this machine or server:
     a. Inspect the unified storage root with `runweld factory root` (change via `runweld factory root <path>` if the human prefers a custom folder).
     b. Ask whether to **create a new factory** or **clone an existing remote factory repo**:
        - Clone existing (reproducible server/laptop setup): `runweld factory clone <name> <git-url>` (clones into `<factories_root>/<name>`, validates `factory.toml`, registers it, and lists `defined_projects`).
        - Create new: run `runweld factory init <name>` (defaults to `<factories_root>/<name>`). Probe installed runners with `runweld tools check` and available models with `runweld tools models <provider>`. Confirm both assignments with the human, then add a factory preset with `runweld profile add <preset> --factory <name> --primary M --primary-provider P --secondary M2 --secondary-provider P2`. Each tier can set its own effort.
        - Register an already-cloned folder outside `factories_root`: `runweld factory add <name> <path>`.
     c. Link or onboard repositories:
        - If the cloned factory already defines projects (`runweld factory show <name>`), run `runweld project link --factory <name>` inside each local repo checkout (auto-matches by `git remote`).
        - Preview a new checkout with `runweld project onboard --factory <name> --check --json` or audit a linked project with `runweld project show --json`. Read `check_audit` for commands, sources, and scope without executing checks. Confirm mandatory checks and optional capabilities (`--capability NAME=INSTRUCTIONS`) when onboarding.
     d. Install the global `/runweld` skill with `runweld skills install` and start the dashboard via `runweld ui` so the human can monitor tasks visually.
   - Knowledge & secrets: keep project notes in `<factory>/projects/<slug>/knowledge.md`, record lessons with `runweld project lesson add --text "..."`, and store machine-local test accounts via `runweld project secrets --init`.
   - Executor profiles & declarative config: manage named presets in `factory.toml` via `runweld profile list|add|use` and start tasks with `runweld task start <id> --goal "..." [--profile <name>]`. Configure per-role overrides (`[executors.<role>]`) in `project.toml` or the task draft. Check `runweld project schema --json` for supported settings and validate with `runweld project validate` or `runweld task config check`. `plan approve` freezes `<task>/run.toml`. Edits afterward report `drifted: true` and require `plan review` and `plan approve`.
4. Stages are strictly enforced in order:
   {stages}
5. Separation of concerns:
   - `clarify` & `prototype` can be led directly in your native AI client via `/runweld` (persisting settled Q&A, artifacts, and handoffs) or driven reactively by the Orchestrator (`runweld run <id> --prep` / `--message "..."`), where a hot `planner` session coordinates parallel `scout` workers and an optional `prototyper`. External plans may also be staged via `runweld plan import <id> --plan <path> [--spec <path>] [--summary <path>]` so `planner` verifies, adapts (if needed), checks `spec.md`/`run.toml`, and drafts `summary.md` before Iron Gate #1 (Planner verifies feature intent on import; bugs require reproduction evidence first).
   - `plan` (Iron Gate #1) confirms shared understanding before Build. Review the optional `spec.md`, `plan.md`, and `summary.md` together with the resolved assignments, checks, runtime (including E2E) and finish settings in `execution_summary` from `runweld plan review --json`. Keep the saved six-section summary. Resolve all `contract_problems` and consult `runweld help guide run-file` for task-scoped requirements and optional `[checks.phases]` hints. `plan approve` (and `runweld approve` on `plan`) requires `--revision`, refuses while Planner has open questions or an unprocessed external import, snapshots the approved materials under `<task>/revisions/<rev>/`, clears the planner session, and immediately opens `build`.
   - `review` runs full project checks and independent code review first (recording every check via `runweld review checks record`), fixes defects, and then runs E2E verification on the clean revision for every automated Done case. Record verifier-authored ordered steps with fresh captures via `review verify result --steps-json` in guided mode. Judge uses the same check and step evidence as the engine.
6. Autonomous execution & session-switch resilience:
   - Install hc from https://herdr.dev/core/. Clean autonomous runs start local hc automatically when installed (or run `hc server start` manually); tasks with an unresolved running worker fail closed if hc is stopped. Foreground and detached runs use only local hc. Use `runweld task list --all-projects` to find live runs.
   - Autonomous requests start one execution daemon per `RUNWELD_STATE_DIR` automatically. Use `runweld daemon start|stop|status` to manage it independently of the UI. On start and while running it reconciles authorized tasks, adopts confirmed workers, and applies eligible saved results. `daemon stop` leaves live workers running. `runweld stop <TASK_ID>` stops just that task and records the stop until explicitly resumed.
   - Observe live attempts with `hc ls` and `hc attach --observe <terminal>` (confirmed live workers and terminals appear in `active_workers[]` on `task status --details --json`, `next --details --json`, and supervised `--detach` responses, alongside `dashboard_url` when `runweld ui` is running or `null` when stopped). Cleanup requires a finished terminal with verified identity. Successful results need committed application. On active tasks only a matching applied repair releases a rejected attempt. On closed tasks failed and stopped terminals wait for all running attempts and pending or uncertain results to clear.
   - From a fresh client, read `runweld next <TASK_ID> --details --json`. For a blocker, inspect `runweld task status <TASK_ID> --details --json` (sanitized `attempts`, `active_workers`, `diagnostics.needs_inspection`, `dashboard_url`) and its logs before retrying. `runweld daemon status` shows pending notifications and next actions. The daemon deduplicates notices and retries failed native Herdr delivery.
   - For `needs_inspection` or an unverified attempt or lease, inspect the worktree, logs and any backup. Plain `run` and daemon restart leave this step blocked. Only after inspection and explicit operator direction, use `runweld run <TASK_ID> --clear-blocker`. Approvals, live workers and round limits still apply.
   - At the automatic round limit, await human direction. `runweld run <TASK_ID> --grant-round` allows one more judge round. For manual review, record the human's direction with `runweld judge verdict pass <TASK_ID> --report "..."` and resume landing. Human Gate still requires acceptance.
   - Compatible retries can resume their phase's session. Sequential fixes and rounds can share a separate task session. Reviews and verdicts start fresh with full diagnostic tool access while the orchestrator verifies tracked code and `HEAD` stay unchanged. See `runweld help guide sessions` and `runweld help guide codex`.
   - Landing requires a record for the judged backup and current HEAD. For guided landing, use `runweld judge land record <TASK_ID> --head <sha>` and add `--summary` for multiple commits. Then verify or explicitly accept a tree difference with a recorded reason before Human Gate. Inspect `runweld human-gate page show <TASK_ID> --json` and pass the reviewed revision to `runweld human-gate accept` with `--page-revision` or `runweld approve` with `--revision`.
7. Human checkpoints: `project onboard`, `clarify` / `clarify bug` (completing via `done`/`approve` requires explicit human confirmation via `--by` and `--words`), `prototype` (`done`/`approve` or `skip` requires `--by` and `--words`), `plan approve` (Iron Gate #1 — atomically approves `spec.md` + `plan.md` + `run.toml`), `judge answer` (if asked), `human-gate accept` (Iron Gate #2).
8. Cancel an active task with `runweld task cancel --by WHO --reason TEXT` to preserve its stage and evidence in a deterministic report. Only confirmed integration queues Reporter or allows `finish report` to retry generation.
9. Ephemeral files (`briefs/`, `logs/`) are retained after finish for UI inspection and retro, then pruned after `[cleanup].retention_days` (default 30) or manually via `runweld prune [--days N] [--dry-run]`.
10. Available guides (`runweld help guide <topic>`): {guides}
11. Available roles (`runweld help role <name>`): {roles}
"""


class TreeParser(argparse.ArgumentParser):
    """ArgumentParser that tracks its subcommand map for uniform `runweld help <path...>`."""

    def __init__(self, *args: Any, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self.subcommand_map: dict[str, TreeParser] = {}

    def add_subparsers(self, **kwargs: Any) -> Any:
        action = super().add_subparsers(**kwargs)
        self.subcommand_map = action.choices
        return action

    def format_help(self) -> str:
        if self.prog == "runweld":
            return ROOT_HELP.format(version=__version__)
        return super().format_help()

    def print_help_for(self, path: list[str]) -> int:
        target: TreeParser = self
        walked: list[str] = []
        for token in path:
            if token not in target.subcommand_map:
                parent_hint = " ".join(["runweld help", *walked]).strip()
                raise RunweldError(
                    "unknown-help",
                    f"unknown command `{token}` under `{target.prog}`",
                    f"run `{parent_hint}` to list valid subcommands",
                    exit_code=2,
                )
            target = target.subcommand_map[token]
            walked.append(token)
        target.print_help()
        return 0


def cmd_help(root_parser: TreeParser, args: Any) -> int:
    tokens = list(args.path or [])
    if not tokens:
        root_parser.print_help()
        return 0
    if tokens[0] == "agents" and len(tokens) == 1:
        print(
            AGENT_HELP.format(
                stages=" -> ".join(STAGES),
                guides=", ".join(sorted({*STAGE_GUIDES, *TOPIC_GUIDES})),
                roles=", ".join(sorted(ROLE_GUIDES)),
            )
        )
        return 0
    if tokens[0] == "guide":
        if len(tokens) != 2:
            print("Available guides:", ", ".join(sorted({*STAGE_GUIDES, *TOPIC_GUIDES})))
            return 0
        print(load_topic_guide(tokens[1]), end="")
        return 0
    if tokens[0] == "role":
        if len(tokens) != 2:
            print("Available roles:", ", ".join(sorted(ROLE_GUIDES)))
            return 0
        print(load_role_guide(tokens[1]), end="")
        return 0
    return root_parser.print_help_for(tokens)
