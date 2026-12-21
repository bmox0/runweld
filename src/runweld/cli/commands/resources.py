"""Commands for inspecting and changing local admission limits."""

from argparse import Namespace

from runweld.cli.common import emit_data
from runweld.core.resources import resource_config_path, set_slot_limits, slot_limits


def cmd_resources(args: Namespace) -> int:
    limits = set_slot_limits(agents=args.agents, checks=args.checks) if args.l2 == "set" else slot_limits()
    return emit_data(
        limits,
        as_json=args.json,
        lines=[
            f"Resource limits ({resource_config_path()})",
            f"  Agents  {limits['agents']}",
            f"  Checks  {limits['checks']}",
        ],
    )
