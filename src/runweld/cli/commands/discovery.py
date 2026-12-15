"""CLI adapters for Stage 1 (clarify & clarify bug) and Stage 2 (prototype) handlers."""

from __future__ import annotations

from runweld.cli.common import cli_handler
from runweld.workflow.discovery import (
    clarify_bug_done,
    clarify_bug_guide,
    clarify_bug_save,
    clarify_bug_start,
    clarify_done,
    clarify_guide,
    clarify_save,
    clarify_skip,
    clarify_start,
    prototype_done,
    prototype_guide,
    prototype_save,
    prototype_skip,
    prototype_start,
)

cmd_clarify_guide = cli_handler(clarify_guide)
cmd_clarify_start = cli_handler(clarify_start)
cmd_clarify_save = cli_handler(clarify_save)
cmd_clarify_done = cli_handler(clarify_done)
cmd_clarify_skip = cli_handler(clarify_skip)

cmd_clarify_bug_guide = cli_handler(clarify_bug_guide)
cmd_clarify_bug_start = cli_handler(clarify_bug_start)
cmd_clarify_bug_save = cli_handler(clarify_bug_save)
cmd_clarify_bug_done = cli_handler(clarify_bug_done)

cmd_prototype_guide = cli_handler(prototype_guide)
cmd_prototype_start = cli_handler(prototype_start)
cmd_prototype_save = cli_handler(prototype_save)
cmd_prototype_done = cli_handler(prototype_done)
cmd_prototype_skip = cli_handler(prototype_skip)

__all__ = [
    "cmd_clarify_bug_done",
    "cmd_clarify_bug_guide",
    "cmd_clarify_bug_save",
    "cmd_clarify_bug_start",
    "cmd_clarify_done",
    "cmd_clarify_guide",
    "cmd_clarify_save",
    "cmd_clarify_skip",
    "cmd_clarify_start",
    "cmd_prototype_done",
    "cmd_prototype_guide",
    "cmd_prototype_save",
    "cmd_prototype_skip",
    "cmd_prototype_start",
]
