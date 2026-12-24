"""Stinter's command line: ``python3.15t -m stinter <command>``.

Stinter runs as a module of the interpreter being profiled, never as a separate
program, because the tap can only load into the interpreter it was built for
(DESIGN.md §6.1). Commands are added here as they are built.
"""

import argparse
import sys
from collections.abc import Callable, Sequence

from stinter import __version__, curve, doctor, document, run, try_


def _run_doctor(_arguments: argparse.Namespace) -> int:
    """Run `doctor`, which takes no options yet.

    Args:
        _arguments: The parsed command line; unused.

    Returns:
        `doctor.run`'s exit status.
    """
    return doctor.run()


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
    doctor_command.set_defaults(handler=_run_doctor)
    curve_command = commands.add_parser(
        "curve",
        help="measure how a program's throughput changes with its thread count",
        usage=(
            "python -m stinter curve [-h] [--threads LIST] [--repeat N] [--rate REGEX] "
            "-- command..."
        ),
        description=(
            "Run a command at several thread counts and print the throughput at each. "
            "Each row is the median of --repeat runs after one warm-up run."
        ),
        epilog=(
            r"example: python -m stinter curve --rate 'calls/s=([\d.]+)M' -- "
            "python bench/r1_partial.py shared 2 {threads}"
        ),
    )
    curve.add_arguments(curve_command)
    curve_command.set_defaults(handler=curve.run)
    run_command = commands.add_parser(
        "run",
        help="run a program and report the objects its threads fight over",
        usage=(
            "python -m stinter run [-h] [--rate N] [--min-share SHARE] [--pin | --no-pin] "
            "[--no-repr] [--out FILE] [--origins] [--dry-run] [--all] -- command..."
        ),
        description=(
            "Run a program inside this interpreter with the sampler on, then name the "
            "shared objects whose reference counts its threads fought over."
        ),
        epilog="example: python -m stinter run -- python bench/r1_partial.py shared 2 16",
    )
    run.add_arguments(run_command)
    run_command.set_defaults(handler=run.run)
    report_command = commands.add_parser(
        "report",
        help="print a report that `run --out FILE` saved",
        description=(
            "Print a saved report again, as the run printed it. Nothing is measured or "
            "judged again: the file holds what the run found."
        ),
        epilog="example: python -m stinter report r1.json --all",
    )
    document.add_arguments(report_command)
    report_command.set_defaults(handler=document.run)
    try_command = commands.add_parser(
        "try",
        help="measure what a program gains when one object's reference count is never written",
        usage=(
            "python -m stinter try [-h] --immortal MODULE:NAME [--only] [--threads LIST] "
            "[--repeat N] [--rate REGEX] -- command..."
        ),
        description=(
            "Run a command at several thread counts, as it is and with one object made "
            "immortal, and print both curves and the gain. An experiment, not a fix: "
            "the object is never freed."
        ),
        epilog=(
            r"example: python -m stinter try --immortal r1_partial:SHARED "
            r"--rate 'calls/s=([\d.]+)M' -- python bench/r1_partial.py shared 2 {threads}"
        ),
    )
    try_.add_arguments(try_command)
    try_command.set_defaults(handler=try_.run)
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
    handler: Callable[[argparse.Namespace], int] = arguments.handler
    return handler(arguments)


if __name__ == "__main__":
    sys.exit(main())
