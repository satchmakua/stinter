"""R3: nearest neighbour over ten million 3-D points, split across threads.

Run it as ``python bench/r3_nearest.py <mode> <threads> [--points N]``:

- ``shared``: the shape from the forum thread. The program builds one list of points and
  one query point as module globals and hands both to every thread with
  ``threading.Thread(args=...)``; each thread scans its own range of indices. The ranges
  don't overlap, but every thread reads the same three floats of the query point on
  every step, and the threads slow each other down.
- ``own-query``: the fix Stinter's report gives for the query point. Each thread reads
  its own ``array.array("d", query_point)``, so the floats it reads are its own.
- ``own-all``: that fix, and a slice of the points made by each thread for itself.
  Reading another thread's list of points falls back to a lock that every thread then
  waits on (DESIGN.md §9), which is a lock wait, not a reference count.

Only the search is timed, not building the points. The rate is distance checks per
second, all threads together, in the ``calls/s=`` shape the other reproducers print.

https://discuss.python.org/t/slower-performance-with-disable-gil-on-threaded-nearest-neighbor-benchmark-10m-points/95365
"""

import argparse
import array
import random
import sys
import threading
import time
from collections.abc import Callable, Sequence

import _harness

POINTS = 10_000_000
"""How many points the search runs over, unless ``--points`` says otherwise."""

SEED = 20250618
"""The seed the points are drawn from, so every run searches the same ones."""


def distance2(a: Sequence[float], b: Sequence[float]) -> float:
    """Square of the distance between two 3-D points.

    Args:
        a: One point.
        b: The other.

    Returns:
        The squared distance.
    """
    return (a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2 + (a[2] - b[2]) ** 2


def scan(
    points: Sequence[Sequence[float]],
    query_point: Sequence[float],
    start: int,
    end: int,
) -> tuple[float, int]:
    """Find the point nearest the query among ``points[start:end]``.

    Args:
        points: The points.
        query_point: The point to search near.
        start: The first index to look at.
        end: One past the last.

    Returns:
        The squared distance to the nearest point and its index in `points`.
    """
    best = float("inf")
    best_index = -1
    for i in range(start, end):
        d = distance2(points[i], query_point)
        if d < best:
            best = d
            best_index = i
    return best, best_index


def find_closest_worker(
    points: list[list[float]],
    query_point: list[float],
    start: int,
    end: int,
    results: list[tuple[float, int]],
    slot: int,
) -> None:
    """Search this thread's range of the shared points, near the shared query point.

    Args:
        points: Every point.
        query_point: The point to search near.
        start: The first index of this thread's range.
        end: One past its last.
        results: Where each thread puts its answer, one slot each.
        slot: This thread's slot.
    """
    results[slot] = scan(points, query_point, start, end)


def own_query_worker(
    points: list[list[float]],
    query_point: list[float],
    start: int,
    end: int,
    results: list[tuple[float, int]],
    slot: int,
) -> None:
    """Search this thread's range near a copy of the query point made of its own floats.

    Args:
        points: Every point.
        query_point: The point to search near.
        start: The first index of this thread's range.
        end: One past its last.
        results: Where each thread puts its answer, one slot each.
        slot: This thread's slot.
    """
    results[slot] = scan(points, array.array("d", query_point), start, end)


def own_all_worker(
    points: list[list[float]],
    query_point: list[float],
    start: int,
    end: int,
    results: list[tuple[float, int]],
    slot: int,
) -> None:
    """Search a slice of the points this thread made, near its own copy of the query point.

    Args:
        points: Every point.
        query_point: The point to search near.
        start: The first index of this thread's range.
        end: One past its last.
        results: Where each thread puts its answer, one slot each.
        slot: This thread's slot.
    """
    best, index = scan(points[start:end], array.array("d", query_point), 0, end - start)
    results[slot] = (best, start + index)


WORKERS: dict[str, Callable[..., None]] = {
    "shared": find_closest_worker,
    "own-query": own_query_worker,
    "own-all": own_all_worker,
}
"""Each mode's thread function."""


def bounds(size: int, threads: int) -> list[tuple[int, int]]:
    """Split ``range(size)`` into one run of indices per thread.

    Args:
        size: How many points there are.
        threads: How many threads share them.

    Returns:
        Each thread's (start, end); the last takes what doesn't divide evenly.
    """
    chunk = size // threads
    return [
        (tid * chunk, (tid + 1) * chunk if tid < threads - 1 else size) for tid in range(threads)
    ]


def threaded_closest_point(
    points: list[list[float]], query_point: list[float], num_threads: int, mode: str
) -> int:
    """Run the search in that many threads and return the index of the nearest point.

    Args:
        points: Every point.
        query_point: The point to search near.
        num_threads: How many threads search.
        mode: One of `WORKERS`.

    Returns:
        The index into `points` of the nearest one.
    """
    results: list[tuple[float, int]] = [(float("inf"), -1)] * num_threads
    threads = []
    for tid, (start, end) in enumerate(bounds(len(points), num_threads)):
        t = threading.Thread(
            target=WORKERS[mode], args=(points, query_point, start, end, results, tid)
        )
        t.start()
        threads.append(t)
    for t in threads:
        t.join()
    return min(results)[1]


def parse(argv: Sequence[str]) -> argparse.Namespace:
    """Read the command line.

    Args:
        argv: The arguments after the program name.

    Returns:
        The mode, the thread count and the number of points.
    """
    parser = argparse.ArgumentParser(
        prog="python bench/r3_nearest.py", description=__doc__.splitlines()[0]
    )
    parser.add_argument("mode", choices=sorted(WORKERS), help="which shape to run")
    parser.add_argument("threads", type=int, help="how many threads search at once")
    parser.add_argument("--points", type=int, default=POINTS, help="how many points to search")
    arguments = parser.parse_args(argv)
    if arguments.threads < 1 or arguments.points < arguments.threads:
        parser.error("threads must be at least 1, and no more than the points")
    return arguments


if __name__ == "__main__":
    arguments = parse(sys.argv[1:])
    draw = random.Random(SEED).random
    points = [[draw(), draw(), draw()] for _ in range(arguments.points)]
    query_point = [draw(), draw(), draw()]
    began = time.perf_counter()
    nearest = threaded_closest_point(points, query_point, arguments.threads, arguments.mode)
    taken = time.perf_counter() - began
    line = _harness.result_line(
        "r3_nearest", arguments.mode, arguments.threads, round(taken, 2), len(points) / taken
    )
    print(f"{line}, nearest {nearest}")
