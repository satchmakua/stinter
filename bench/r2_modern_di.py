"""R2: modern-di resolving one singleton from every thread (modern-di issue 435).

Run it as ``python bench/r2_modern_di.py <mode> <seconds> <threads>``:

- ``shared``: every thread resolves the same cached provider from the module-level
  `CONTAINER`, so each resolve takes and drops references to the one `Service` and to the
  container's shared machinery. The issue measured 0.64x at 4 threads.
- ``isolated``: the control, the issue's "fully thread-local" row. Each thread builds its
  own type, provider and container, and resolves its own singleton.

modern-di is pinned to 3.4.0, released on 2026-08-30, the day the issue was written.

https://github.com/modern-python/modern-di/issues/435
"""

import sys
import time

from modern_di import Container, Group, Scope, providers

import _harness


class Service:
    """The singleton every thread asks for in ``shared`` mode. This is the contended object."""


class Dependencies(Group):
    """The provider group.

    Attributes:
        service: One `Service`, built once and cached for the application.
    """

    service = providers.Factory(Service, scope=Scope.APP, cache=True)


CONTAINER = Container(groups=[Dependencies])
"""The one container every thread resolves from in ``shared`` mode."""


def resolve_shared(seconds: float) -> tuple[int, float]:
    """Resolve `Service` from `CONTAINER` in a loop for about that many seconds.

    Args:
        seconds: How long to run.

    Returns:
        The number of resolves made and the seconds they took.
    """
    clock = time.perf_counter
    chunk = _harness.CHUNK
    calls = 0
    start = clock()
    deadline = start + seconds
    while clock() < deadline:
        for _ in range(chunk):
            CONTAINER.resolve(Service)
        calls += chunk
    return calls, clock() - start


def resolve_own(seconds: float) -> tuple[int, float]:
    """Resolve a singleton that only this thread has, in a loop for about that many seconds.

    Args:
        seconds: How long to run.

    Returns:
        The number of resolves made and the seconds they took.
    """

    class OwnService:
        """This thread's singleton."""

    class OwnDependencies(Group):
        """This thread's provider group.

        Attributes:
            service: This thread's `OwnService`, built once and cached.
        """

        service = providers.Factory(OwnService, scope=Scope.APP, cache=True)

    container = Container(groups=[OwnDependencies])
    clock = time.perf_counter
    chunk = _harness.CHUNK
    calls = 0
    start = clock()
    deadline = start + seconds
    while clock() < deadline:
        for _ in range(chunk):
            container.resolve(OwnService)
        calls += chunk
    return calls, clock() - start


if __name__ == "__main__":
    sys.exit(
        _harness.main(__doc__.splitlines()[0], {"shared": resolve_shared, "isolated": resolve_own})
    )
