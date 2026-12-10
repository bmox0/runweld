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

ROOT_HELP = """Runweld {version} — Global Factory & stage-first workflow CLI for parallel AI agents

Usage:
  runweld <command> [subcommand...] [args...]
  runweld help [command [subcommand...]]

Start here:
  runweld next [TASK_ID] [-p PROJECT] [--details] [--json]   See current stage, actions, and instructions

Base commands (13):
  help         Terminal help, workflow guides (`help guide`), agent roles (`help role`), `help agents`
  factory      Manage git-backed factory knowledge repos (`init`, `add`, `list`, `show`, `remove`)
  project      Onboard, link, and inspect projects (`onboard`, `link`, `unlink`, `list`, `show`, `secrets`, `lesson`)
  next         Route to what is due next (auto-detects task in worktree or summarizes globally)
  task         Manage tasks (`start [--profile NAME]`, `list`, `status`, `setup`, `path`, `handoff`, `complete`, `cancel`)
  admin        CLI & config tools (`update cli`, `run show|check`, `executor show`, `profile list|add|use`, `prune`)
  ui           Global multi-project Runweld UI daemon (`ui [start|stop|status|serve|open]`)
  run          Autonomously drive an approved task through parallel build, review, and judge
  tools        Probe and test installed CLI runners (`check`, `test <provider>`)
  session      Interactive single-window task session (REPL or single turn with `-m`)
  approve      Approve the current stage checkpoint (`grill|prototype|spec|plan|human-gate`) with handoff
  skip         Skip an optional discovery stage (`grill` feature or `prototype`)
  handoff      Generate `<task>/handoff.md` and reset planner context into a fresh session

Workflow stages (9, strictly ordered by State Machine):
  grill        Stage 1: feature interview (`start|save|done --by --words|skip --by --words|guide`) or bug repro (`bug start|save|done --by --words|guide`)
  prototype    Stage 2: optional prototype (`start|save|done --by --words|skip --by --words|guide`)
  spec         Stage 3: OpenSpec *what & why* (`list|show|start|check|approve|apply|guide`)
  plan         Stage 4: implementation plan *how* (`start|compile|review|approve|base|guide`)
  build        Stage 5: phases & rounds (`start|phase|owner|grant|decision|round|guide`)
  review       Stage 6: parallel verification (`start|checks record|brief|finding|complete|verify|fix|guide`)
  judge        Stage 7: fresh primary judge & hybrid land (`brief|answer|verdict|land|guide`)
  human-gate   Stage 8: human review (`page write|show`, `note add|edit|drop`, `accept`, `guide`)
  finish       Stage 9: merge / PR & cleanup (`apply|link|confirm|cleanup|guide`)

Examples:
  runweld factory init personal ~/repos/personal-factory
  runweld project onboard --factory personal
  runweld admin profile add codex --primary-provider codex --primary-model o3 --secondary-provider codex --secondary-model o4-mini --default
  runweld admin profile list
  runweld admin profile use codex --project
  runweld task start report-search --goal "Find reports by title" --profile codex
  runweld session report-search
  runweld next report-search --details
  runweld ui
  runweld help plan approve
"""

AGENT_HELP = """# Runweld v9 Agent Guide

1. Always start or resume with `runweld next [TASK_ID] [--details] [--json]`.
2. Target repositories stay zero-footprint (no `runweld.lock`, no `.runweld/`, no `.gitignore` edits).
   - Project configs, `AGENTS.md`, and `lessons.md` live in your git-backed Factory repository.
   - Isolated task worktrees, artifacts, local secrets, and SQLite WAL state live under `$RUNWELD_STATE_DIR` (`~/.local/state/runweld`).
   - Product specs (`docs/spec/`), `CONTEXT.md`, and ADRs stay inside the target repository with the code.
3. First-time setup & project onboarding (`runweld help guide factory`):
   - Init or register a factory: `runweld factory init <name> <path> --primary-provider P --primary-model M --secondary-provider P2 --secondary-model M2` (or `runweld factory add <name> <path>`).
   - Preview onboarding in a repo: `runweld project onboard --check` (read-only; confirm checks & executors with the human).
   - Apply onboarding: `runweld project onboard --factory <name>` (or `runweld project link --factory <name>` on another machine).
   - Knowledge & secrets: edit `<factory>/projects/<slug>/AGENTS.md`, record lessons with `runweld project lesson add --text "..."`, and store machine-local test accounts via `runweld project secrets --init`.
   - Executor profiles: manage named presets in `factory.toml` via `runweld admin profile list|add|use` and start tasks with `runweld task start <id> --goal "..." --profile <name>`.
4. Stages are strictly enforced in order:
   {stages}
5. Separation of concerns:
   - `spec` defines **what & why** (`spec.md` -> `docs/spec/`).
   - `plan` defines **how** (`plan.md` + `summary.md`). Plan approval immediately opens `build`.
   - `review` runs checks, code review, and E2E verify **in parallel**; record every check via `runweld review checks record`.
6. Single-session & autonomous execution:
   - By default one task runs in a single session (or via the Runweld engine/UI) from `grill` through `finish`.
   - After `plan approve`, prefer running `runweld run <TASK_ID>` so the Runweld IoC engine drives `build -> review -> judge -> land` autonomously until `human-gate` (instead of orchestrating phases manually in chat).
   - Heavy implementation, review, verify, and judge work runs in isolated role contexts using the approved executors.
   - Any task can be resumed from a fresh session at any stage with `runweld next <id> --details`.
7. Human checkpoints: `project onboard`, `grill` / `grill bug` (completing via `done` or skipping via `skip` requires explicit human confirmation via `--by` and `--words`), `prototype` (`done` or `skip` requires `--by` and `--words`), `spec approve`, `plan approve`, `judge answer` (if asked), `human-gate accept`.
8. Ephemeral files (`briefs/`, `logs/`) are retained after finish for UI inspection and retro, then pruned after `[cleanup].retention_days` (default 30) or manually via `runweld admin prune [--days N] [--dry-run]`.
9. Available guides (`runweld help guide <topic>`): {guides}
10. Available roles (`runweld help role <name>`): {roles}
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
