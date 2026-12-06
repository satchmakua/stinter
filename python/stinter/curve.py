"""`stinter curve`: how a program's throughput changes with its thread count.

The command is run at each thread count with ``{threads}`` replaced by the count. Each
point is the median of several runs after one discarded warm-up run (DESIGN.md §6.1).

Two ways to read a run:

- With ``--rate REGEX``, the program prints its own throughput and the regex captures the
  number from the last output line that matches. Bigger is better.
- Without it, the program is taken to do a fixed amount of work, and the run's wall time
  is the measurement. Smaller is better.

The pure parts (parsing, substitution, reading a rate, the table) are separate from the
part that starts processes, so they can be tested with tables.
"""

import argparse
import math
import os
import platform
import re
import statistics
import subprocess
import sys
import time
from collections.abc import Sequence
from dataclasses import dataclass

PLACEHOLDER = "{threads}"
"""What the thread count replaces in the command."""

DEFAULT_THREADS = (1, 2, 4, 8, 16)
"""The thread counts measured when ``--threads`` isn't given."""

DEFAULT_REPEAT = 5
"""The measured runs per point when ``--repeat`` isn't given."""


class CurveError(Exception):
    """Something the person running `curve` has to fix, worded for them."""


@dataclass(frozen=True)
class Point:
    """One row of the curve.

    Attributes:
        threads: The thread count the command ran with.
        value: The median of the measured runs: a rate, or seconds of wall time.
        samples: Every measured run, in the order they ran.
    """

    threads: int
    value: float
    samples: tuple[float, ...]


def parse_threads(text: str) -> tuple[int, ...]:
    """Read a ``--threads`` value such as ``1,2,4,8,16``.

    Args:
        text: Thread counts separated by commas.

    Returns:
        The counts, in the order given.

    Raises:
        CurveError: If the text is empty, or a count isn't a whole number above zero.
    """
    counts: list[int] = []
    for part in text.split(","):
        if not part.strip().isdecimal() or int(part) < 1:
            raise CurveError(
                f"--threads takes whole numbers above zero, separated by commas, not {text!r}."
            )
        counts.append(int(part))
    return tuple(counts)


def compile_rate(pattern: str) -> re.Pattern[str]:
    """Compile a ``--rate`` regex and check it captures something.

    Args:
        pattern: The regular expression, with one group around the number.

    Returns:
        The compiled pattern.

    Raises:
        CurveError: If the pattern isn't valid, or has no capture group.
    """
    try:
        compiled = re.compile(pattern)
    except re.error as problem:
        raise CurveError(f"--rate isn't a valid regular expression: {problem}.") from problem
    if compiled.groups < 1:
        raise CurveError(
            r"--rate needs a capture group around the number, like 'calls/s=([\d.]+)M'."
        )
    return compiled


def substitute(command: Sequence[str], threads: int) -> list[str]:
    """Put a thread count into the command.

    Args:
        command: The command and its arguments, with ``{threads}`` in at least one.
        threads: The count to put there.

    Returns:
        The command to run.

    Raises:
        CurveError: If no argument contains ``{threads}``.
    """
    if not any(PLACEHOLDER in argument for argument in command):
        raise CurveError(
            f"The command has no {PLACEHOLDER} in it, so every run would be the same. "
            f"Put {PLACEHOLDER} where the thread count goes."
        )
    return [argument.replace(PLACEHOLDER, str(threads)) for argument in command]


def extract_rate(output: str, pattern: re.Pattern[str]) -> float | None:
    """Find the rate a program printed.

    Args:
        output: Everything the program wrote to standard output.
        pattern: The ``--rate`` regex; its first group is the number.

    Returns:
        The number from the last line that matches, or None if no line matches or the
        captured text isn't a number.
    """
    for line in reversed(output.splitlines()):
        match = pattern.search(line)
        if match is None:
            continue
        try:
            return float(match.group(1))
        except ValueError:
            return None
    return None


def speedup(point: Point, baseline: Point, *, higher_is_better: bool) -> float:
    """Compare a point with the first one.

    Args:
        point: The row being described.
        baseline: The first row, normally one thread.
        higher_is_better: True for rates, False for wall time.

    Returns:
        How many times better `point` is than `baseline`; below 1 means worse.
    """
    if higher_is_better:
        return point.value / baseline.value
    return baseline.value / point.value


def format_value(value: float) -> str:
    """Format a rate or a time for the table.

    Args:
        value: The number.

    Returns:
        Whole numbers with separators from a thousand up; below that two decimals, or
        more below 1, so the value keeps three significant figures (``0.0123``).
    """
    if abs(value) >= 1000:
        return f"{value:,.0f}"
    places = 2 if abs(value) >= 1 or value == 0 else 2 - math.floor(math.log10(abs(value)))
    return f"{value:.{places}f}"


def header(unit: str) -> str:
    """Format the table's first line.

    Args:
        unit: The measurement's column title, ``rate`` or ``seconds``.

    Returns:
        The column titles.
    """
    return f"{'threads':>7}  {unit:>12}  {'speedup':>8}"


def row(point: Point, baseline: Point, *, higher_is_better: bool) -> str:
    """Format one point as a table line.

    Args:
        point: The row to print.
        baseline: The first row.
        higher_is_better: True for rates, False for wall time.

    Returns:
        The thread count, the median and the speedup, aligned under `header`.
    """
    ratio = speedup(point, baseline, higher_is_better=higher_is_better)
    return f"{point.threads:>7}  {format_value(point.value):>12}  {ratio:>7.2f}x"


def footer(repeat: int) -> str:
    """Say how the numbers were taken and on what.

    Args:
        repeat: The measured runs per point.

    Returns:
        One line: the method, then the kernel (which names WSL2 when it is WSL2), the
        processor architecture and the processor count.
    """
    runs = "1 run" if repeat == 1 else f"{repeat} runs"
    return (
        f"Each row is the median of {runs}, after one warm-up run. "
        f"Measured on {platform.system()} {platform.release()}, {platform.machine()}, "
        f"{os.process_cpu_count()} CPUs."
    )


def run_once(command: Sequence[str], threads: int, pattern: re.Pattern[str] | None) -> float:
    """Run the command once and take its measurement.

    Args:
        command: The command with the thread count already in it.
        threads: That thread count, for error messages.
        pattern: The ``--rate`` regex, or None to measure wall time.

    Returns:
        The rate the program printed, or the seconds it took.

    Raises:
        CurveError: If the command can't start, exits with a failure, or prints no line
            that ``--rate`` matches.
    """
    start = time.perf_counter()
    try:
        result = subprocess.run(command, capture_output=True, text=True, check=False)
    except OSError as problem:
        raise CurveError(f"Couldn't start {command[0]!r}: {problem.strerror}.") from problem
    seconds = time.perf_counter() - start
    at = f"at {threads} thread" if threads == 1 else f"at {threads} threads"
    if result.returncode != 0:
        last = (result.stderr.strip().splitlines() or ["it wrote nothing to standard error"])[-1]
        raise CurveError(f"The command exited with status {result.returncode} {at}: {last}")
    if pattern is None:
        return seconds
    rate = extract_rate(result.stdout, pattern)
    if rate is None:
        last = (result.stdout.strip().splitlines() or ["(nothing)"])[-1]
        raise CurveError(
            f"No output line gave a number for --rate {pattern.pattern!r} {at}. "
            f"The program's last line was: {last}"
        )
    return rate


def measure_point(
    command: Sequence[str], threads: int, repeat: int, pattern: re.Pattern[str] | None
) -> Point:
    """Measure one thread count: a discarded warm-up run, then the measured runs.

    Args:
        command: The command, with ``{threads}`` still in it.
        threads: The thread count to measure.
        repeat: How many measured runs to take the median of.
        pattern: The ``--rate`` regex, or None to measure wall time.

    A command with no ``{threads}``, or a run that fails, stops the measurement with the
    `CurveError` from `substitute` or `run_once`.

    Returns:
        The point.
    """
    ready = substitute(command, threads)
    run_once(ready, threads, pattern)
    samples = tuple(run_once(ready, threads, pattern) for _ in range(repeat))
    return Point(threads=threads, value=statistics.median(samples), samples=samples)


def add_arguments(parser: argparse.ArgumentParser) -> None:
    """Add `curve`'s options to its parser.

    Args:
        parser: The parser for the `curve` command.
    """
    parser.add_argument(
        "--threads",
        default=",".join(str(count) for count in DEFAULT_THREADS),
        metavar="LIST",
        help="thread counts to run at, separated by commas (default: %(default)s)",
    )
    parser.add_argument(
        "--repeat",
        type=int,
        default=DEFAULT_REPEAT,
        metavar="N",
        help="measured runs per thread count; the median is reported (default: %(default)s)",
    )
    parser.add_argument(
        "--rate",
        metavar="REGEX",
        help=(
            "read throughput from the program's last output line that matches, taking the "
            r"number from the first group, like 'calls/s=([\d.]+)M'. Without it, the "
            "program's wall time is measured"
        ),
    )
    parser.add_argument(
        "program",
        nargs="+",
        metavar="command",
        help=f"the command to run, after --, with {PLACEHOLDER} where the thread count goes",
    )


def measure(arguments: argparse.Namespace) -> None:
    """Measure the curve and print it, one row as each thread count finishes.

    Args:
        arguments: The parsed options from `add_arguments`.

    Raises:
        CurveError: If an option is wrong, the command has no ``{threads}``, or a run fails.
    """
    command: list[str] = arguments.program
    counts = parse_threads(arguments.threads)
    if arguments.repeat < 1:
        raise CurveError("--repeat takes a whole number above zero.")
    pattern = compile_rate(arguments.rate) if arguments.rate is not None else None
    substitute(command, counts[0])
    higher_is_better = pattern is not None
    print(header("rate" if higher_is_better else "seconds"), flush=True)
    baseline: Point | None = None
    for threads in counts:
        point = measure_point(command, threads, arguments.repeat, pattern)
        baseline = baseline or point
        print(row(point, baseline, higher_is_better=higher_is_better), flush=True)
    print(footer(arguments.repeat))


def run(arguments: argparse.Namespace) -> int:
    """Run `stinter curve`.

    Args:
        arguments: The parsed options from `add_arguments`.

    Returns:
        The process exit status: 0 when every point was measured, 1 when something has
        to be fixed first; the reason goes to standard error.
    """
    try:
        measure(arguments)
    except CurveError as problem:
        print(problem, file=sys.stderr)
        return 1
    return 0
