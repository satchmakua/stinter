"""R4: CPython's own scaling benchmarks, one at a time, on the harness the reproducers use.

Run it as ``python bench/r4_ftscaling.py <benchmark> <seconds> <threads>``, where the
benchmark is any name `vendor/ftscalingbench.py` registers (``deepcopy``, ``descriptor``,
...). Every thread calls that benchmark's function over and over; a call is one run of it at
a work scale of 1 (a thousand iterations of its loop for most), and the rate is calls per
second, all threads together.

`vendor/ftscalingbench.py` prints how much faster each benchmark ran on N threads than on
one, which `stinter curve` and `stinter try` can't read as a rate. This runs the same
functions, unchanged, and prints the ``calls/s=`` line instead. R4 is the benchmarks that
don't scale on the interpreter at hand (DESIGN.md §7.1); the rest are controls.
"""

import sys
import time
from collections.abc import Callable
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent / "vendor"))

import ftscalingbench  # type: ignore[import-not-found]  # noqa: E402 - vendored, not type-checked

import _harness  # noqa: E402

ftscalingbench.WORK_SCALE = 1


def worker(benchmark: Callable[[], object]) -> _harness.Worker:
    """Make one thread's loop for a benchmark.

    Args:
        benchmark: The function `ftscalingbench` registered.

    Returns:
        A loop that calls it for about the seconds it is given.
    """

    def loop(seconds: float) -> tuple[int, float]:
        """Call the benchmark for about that many seconds.

        Args:
            seconds: How long to run.

        Returns:
            The number of calls made and the seconds they took.
        """
        clock = time.perf_counter
        calls = 0
        start = clock()
        deadline = start + seconds
        while clock() < deadline:
            benchmark()
            calls += 1
        return calls, clock() - start

    return loop


MODES = {name: worker(function) for name, function in ftscalingbench.ALL_BENCHMARKS.items()}
"""Every benchmark `ftscalingbench` registers, by name."""


if __name__ == "__main__":
    sys.exit(_harness.main(__doc__.splitlines()[0], MODES))
