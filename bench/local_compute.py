"""A control: arithmetic over data only its own thread has, so there is nothing to fight over.

Run it as ``python bench/local_compute.py local <seconds> <threads>``:

- ``local``: each thread builds its own list of floats and, call after call, folds it into
  a running sum. Every object a call touches was made by the thread that touches it, so
  every reference count changes on its owner's own field and none takes the shared path
  twice from two threads. It scales with the processors, and Stinter's report for it must
  have no finding (DESIGN.md §7.1).
"""

import sys
import time

import _harness

SIZE = 64
"""How many floats each thread's list holds."""


def fold(values: list[float], total: float) -> float:
    """Fold a list into a running sum: one call of the measured loop.

    Args:
        values: This thread's own floats.
        total: The sum so far.

    Returns:
        The new sum, kept small so it never overflows.
    """
    for value in values:
        total = total * 0.5 + value * value
    return total


def compute_local(seconds: float) -> tuple[int, float]:
    """Fold this thread's own list into a sum, in a loop, for about that many seconds.

    Args:
        seconds: How long to run.

    Returns:
        The number of calls made and the seconds they took.
    """
    values = [float(index) / SIZE for index in range(SIZE)]
    clock = time.perf_counter
    chunk = _harness.CHUNK
    total = 0.0
    calls = 0
    start = clock()
    deadline = start + seconds
    while clock() < deadline:
        for _ in range(chunk):
            total = fold(values, total)
        calls += chunk
    return calls, clock() - start


if __name__ == "__main__":
    sys.exit(_harness.main(__doc__.splitlines()[0], {"local": compute_local}))
