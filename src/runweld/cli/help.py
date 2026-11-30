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

ROOT_HELP = """Runweld {version} — stage-first workflow CLI for parallel AI agents

Usage:
  runweld <command> [subcommand...] [args...]
  runweld help [command [subcommand...]]

Start here:
  runweld next [TASK_ID] [--details] [--json]   See current stage, actions, and instructions

Base commands (6):
  help         Terminal help, workflow guides (`help guide`), agent roles (`help role`), `help agents`
  onboard      Check or apply repository onboarding (`check`, `apply`)
  next         Route to what is due next (auto-detects task inside a worktree)
  task         Manage tasks (`start`, `list`, `status`, `setup`, `path`, `handoff`, `complete`, `cancel`)
  admin        CLI/project settings (`update cli|project`, `run show|check`, `executor show`)
  ui           Open local read-only desktop dashboard (`runweld ui [TASK_ID] [--port N] [--no-open]`)

Workflow stages (9, strictly ordered by State Machine):
  grill        Stage 1: feature interview (`start|save|done|skip|guide`) or bug repro (`bug start|save|done|guide`)
  prototype    Stage 2: optional prototype (`start|save|done|skip|guide`)
  spec         Stage 3: OpenSpec *what & why* (`list|show|start|check|approve|apply|guide`)
  plan         Stage 4: implementation plan *how* (`start|compile|review|approve|base|guide`)
  build        Stage 5: phases & rounds (`start|phase|owner|grant|decision|round|guide`)
  review       Stage 6: parallel verification (`start|checks record|brief|finding|complete|verify|fix|guide`)
  judge        Stage 7: fresh primary judge & hybrid land (`brief|answer|verdict|land|guide`)
  human-gate   Stage 8: human review (`page write|show`, `note add|edit|drop`, `accept`, `guide`)
  finish       Stage 9: merge / PR & cleanup (`apply|link|confirm|cleanup|guide`)

Examples:
  runweld onboard check
  runweld task start report-search --goal "Find reports by title"
  runweld next report-search --details
  runweld help plan approve
  runweld help guide tdd
  runweld help role reviewer
"""

AGENT_HELP = """# Runweld v8 Agent Guide

1. Always start or resume with `runweld next [TASK_ID] [--details] [--json]`.
2. Each task runs in its own isolated git worktree (`.runweld/trees/<id>`), branch (`runweld/<id>`), port, and `state.json`.
   You can run multiple tabs/agents in parallel on different tasks without interference.
3. Stages are strictly enforced in order:
   {stages}
4. Separation of concerns:
   - `spec` defines **what & why** (`spec.md` -> `docs/spec/`).
   - `plan` defines **how** (`plan.md` + `summary.md`). Plan approval immediately opens `build`.
   - `review` runs checks, code review, and E2E verify **in parallel**; record every check via `runweld review checks record`.
5. Human checkpoints: `onboard`, `grill` / `grill bug`, `prototype`, `spec approve`, `plan approve`, `judge answer` (if asked), `human-gate accept`.
6. Available guides (`runweld help guide <topic>`): {guides}
7. Available roles (`runweld help role <name>`): {roles}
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
