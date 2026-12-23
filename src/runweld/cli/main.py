"""CLI entrypoint for Runweld."""

from __future__ import annotations

import sys

from runweld.cli.parser import build_parser
from runweld.errors import RunweldError


def _wake_inbox_if_needed() -> None:
    conn_mod = sys.modules.get("runweld.state.connection")
    if conn_mod is not None and conn_mod.consume_inbox_wake_needed():
        from runweld.engine.supervisor import wake_inbox_daemon

        wake_inbox_daemon()


def main(argv: list[str] | None = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    parser = build_parser()
    if not raw:
        parser.print_help()
        return 0
    try:
        args = parser.parse_args(raw)
        handler = getattr(args, "handler", None)
        if handler is None:
            parser.print_help()
            return 2
        return int(handler(args) or 0)
    except RunweldError as exc:
        print(exc.format(), file=sys.stderr)
        return exc.exit_code
    finally:
        _wake_inbox_if_needed()


if __name__ == "__main__":
    sys.exit(main())
