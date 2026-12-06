r"""Timing shared by the reproducers: start the threads together, count calls, print a rate.

Each reproducer keeps its own hot loop, because the lines of that loop are what Stinter's
report has to name. This module only starts the threads, lines them up, and prints the
result in one shape, so `stinter curve --rate 'calls/s=([\\d.]+)M'` reads every program
the same way.

Nothing here is shared between threads while the clock runs: each thread writes its own
slot of a list once, after its loop has finished.
"""

import argparse
import math
import platform
import sys
import threading
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

CHUNK = 1000
"""Calls a worker makes between two looks at the clock."""

WARM_UP_SECONDS = 0.2
"""How long every thread runs its loop before the measured run starts."""

type Worker = Callable[[float], tuple[int, float]]
"""Runs one thread's loop for about that many seconds; returns (calls made, seconds taken)."""


def measure(worker: Worker, threads: int, seconds: float) -> float:
    """Run `worker` in that many threads at once and add up their rates.

    Every thread first runs the loop for `WARM_UP_SECONDS`, so the interpreter has
    specialised the bytecode, then all of them start the measured run together.

    Args:
        worker: One thread's loop.
        threads: How many threads run it at the same time.
        seconds: How long each thread's measured run lasts.

    Returns:
        Calls per second, all threads together.
    """
    rates = [0.0] * threads
    warmed_up = threading.Barrier(threads)

    def run(slot: int) -> None:
        worker(WARM_UP_SECONDS)
        warmed_up.wait()
        calls, taken = worker(seconds)
        rates[slot] = calls / taken

    pool = [threading.Thread(target=run, args=(slot,)) for slot in range(threads)]
    for thread in pool:
        thread.start()
    for thread in pool:
        thread.join()
    return sum(rates)


def describe_interpreter() -> str:
    """Say which interpreter produced the number, for the end of the result line.

    Returns:
        For example ``CPython 3.15.2, GIL off``.
    """
    version = ".".join(str(part) for part in sys.version_info[:3])
    gil_enabled: Callable[[], bool] = getattr(sys, "_is_gil_enabled", lambda: True)
    gil = "on" if gil_enabled() else "off"
    return f"{platform.python_implementation()} {version}, GIL {gil}"


def millions(rate: float) -> str:
    """Write a rate in millions, with two decimals and at least three significant figures.

    Args:
        rate: Calls per second.

    Returns:
        For example ``3.39`` for 3,390,000 and ``0.0123`` for 12,300, so a program that
        makes thousands of calls a second still shows how it scales.
    """
    value = rate / 1e6
    places = 2 if value <= 0 else max(2, 2 - math.floor(math.log10(value)))
    return f"{value:.{places}f}"


def result_line(program: str, mode: str, threads: int, seconds: float, rate: float) -> str:
    """Format the one line a reproducer prints.

    Args:
        program: The reproducer's name.
        mode: Which of its shapes ran.
        threads: How many threads ran.
        seconds: How long the measured run lasted.
        rate: Calls per second, all threads together.

    Returns:
        The line, starting with ``calls/s=`` and the rate in millions.
    """
    plural = "" if threads == 1 else "s"
    return (
        f"calls/s={millions(rate)}M  {program} {mode}, {threads} thread{plural}, "
        f"{seconds:g} s, {describe_interpreter()}"
    )


def main(description: str, modes: Mapping[str, Worker], argv: Sequence[str] | None = None) -> int:
    """Parse ``<mode> <seconds> <threads>``, run that shape, and print its rate.

    Args:
        description: What the reproducer shows, for ``--help``.
        modes: The shapes the reproducer can run, by name.
        argv: The arguments after the program name. None reads them from `sys.argv`.

    Returns:
        The process exit status, always 0. Bad arguments exit with status 2 through
        `argparse` instead of returning.
    """
    program = Path(sys.argv[0]).stem
    parser = argparse.ArgumentParser(prog=f"python bench/{program}.py", description=description)
    parser.add_argument("mode", choices=sorted(modes), help="which shape to run")
    parser.add_argument("seconds", type=float, help="how long each thread's measured run lasts")
    parser.add_argument("threads", type=int, help="how many threads run at once")
    arguments = parser.parse_args(argv)
    if arguments.seconds <= 0 or arguments.threads < 1:
        parser.error("seconds must be above 0 and threads at least 1")
    rate = measure(modes[arguments.mode], arguments.threads, arguments.seconds)
    print(result_line(program, arguments.mode, arguments.threads, arguments.seconds, rate))
    return 0
