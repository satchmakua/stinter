"""Stinter's command line: ``python3.15t -m stinter <command>``.

Stinter runs as a module of the interpreter being profiled, never as a separate
program, because the tap can only load into the interpreter it was built for
(DESIGN.md §6.1). Commands are added here as they are built; `doctor` is the first.
"""

import argparse
import sys
from collections.abc import Callable, Sequence

from stinter import __version__, doctor


def build_parser() -> argparse.ArgumentParser:
    """Build the argument parser for every Stinter command.

    Returns:
        The parser. Each command stores the function that runs it as `handler`.
    """
    parser = argparse.ArgumentParser(
        prog="python -m stinter",
        description=(
            "Name the shared objects whose reference counts threads fight over "
            "in free-threaded Python."
        ),
    )
    parser.add_argument("--version", action="version", version=f"Stinter {__version__}")
    commands = parser.add_subparsers(dest="command", metavar="<command>", required=True)
    doctor_command = commands.add_parser(
        "doctor",
        help="check that this interpreter can be profiled",
        description="Check the interpreter, its build and the functions the tap hooks.",
    )
    doctor_command.set_defaults(handler=doctor.run)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run one Stinter command.

    Args:
        argv: The arguments after the program name. None reads them from `sys.argv`.

    Returns:
        The process exit status: 0 on success, 1 when the command reports a problem.
        Bad arguments exit with status 2 through `argparse` instead of returning.
    """
    arguments = build_parser().parse_args(argv)
    handler: Callable[[], int] = arguments.handler
    return handler()


if __name__ == "__main__":
    sys.exit(main())
