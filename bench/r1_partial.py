"""R1: one `functools.partial` called by every thread (CPython issue 159157).

Run it as ``python bench/r1_partial.py <mode> <seconds> <threads>``:

- ``shared``: every thread calls the module-level `SHARED`. On CPython 3.15 each call takes
  and drops references to the partial's function, its arguments and its keywords, so the
  threads write the same reference counts and the total rate falls as threads are added.
- ``perthread``: the control. Each thread builds its own partial over its own copy of the
  function, so no reference count is written by two threads. It scales.

https://github.com/python/cpython/issues/159157
"""

import functools
import sys
import time
import types

import _harness


def f(x: int) -> int:
    """Return the argument. The work is the call, not the body.

    Args:
        x: Any integer.

    Returns:
        `x`.
    """
    return x


SHARED = functools.partial(f, 1)
"""The one partial every thread calls in ``shared`` mode. This is the contended object."""


def call_shared(seconds: float) -> tuple[int, float]:
    """Call `SHARED` in a loop for about that many seconds.

    Args:
        seconds: How long to run.

    Returns:
        The number of calls made and the seconds they took.
    """
    clock = time.perf_counter
    chunk = _harness.CHUNK
    calls = 0
    start = clock()
    deadline = start + seconds
    while clock() < deadline:
        for _ in range(chunk):
            SHARED()
        calls += chunk
    return calls, clock() - start


def call_own(seconds: float) -> tuple[int, float]:
    """Call a partial that only this thread has, in a loop for about that many seconds.

    Args:
        seconds: How long to run.

    Returns:
        The number of calls made and the seconds they took.
    """
    own_f = types.FunctionType(f.__code__, f.__globals__, f.__name__)
    own = functools.partial(own_f, 1)
    clock = time.perf_counter
    chunk = _harness.CHUNK
    calls = 0
    start = clock()
    deadline = start + seconds
    while clock() < deadline:
        for _ in range(chunk):
            own()
        calls += chunk
    return calls, clock() - start


if __name__ == "__main__":
    sys.exit(_harness.main(__doc__.splitlines()[0], {"shared": call_shared, "perthread": call_own}))
