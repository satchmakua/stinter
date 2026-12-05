"""Type stubs for the tap, the native extension built from ``rust/tap``."""

from typing import Final, TypedDict

MAX_ENTRY_BYTES: Final[int]
"""The most bytes `entry_bytes` will read."""

def symbol_address(name: str) -> int | None:
    """Return the address of an exported symbol in this process.

    Args:
        name: The symbol's name, such as ``_Py_DecRefShared``.

    Returns:
        The address, or None when nothing loaded into the process exports `name`.
    """

def entry_bytes(name: str, length: int) -> bytes | None:
    """Return the first bytes of an exported function's machine code.

    Args:
        name: The function's symbol name.
        length: How many bytes to read, at most `MAX_ENTRY_BYTES`. The result is
            shorter when the function starts that close to the end of a memory page.

    Returns:
        The bytes, or None when `name` isn't exported or `length` is over the limit.
    """

class ObjectRow(TypedDict):
    """What the tap has seen of one object address.

    Attributes:
        address: The object's address. A number only: the object may be gone.
        type: The type pointer the most recent sample saw.
        samples: Sampled calls on this address.
        threads: How many distinct threads were sampled on it.
        cycles: The sum of the sampled calls' time stamp ticks.
        median_cycles: The median time stamp ticks of a sampled call.
        windows: The 10 ms windows in which it was sampled.
        overlap_windows: Of those, the windows with two or more threads on it.
        sites: Where the calls came from, most first: the code object's address, the
            frame's instruction pointer, the C return address, and the sampled calls.
    """

    address: int
    type: int
    samples: int
    threads: int
    cycles: int
    median_cycles: int
    windows: int
    overlap_windows: int
    sites: list[tuple[int, int, int, int]]

class Snapshot(TypedDict):
    """What the tap has seen so far.

    Attributes:
        rate: The sampling rate, 1 call in this many; 0 if the tap never started.
        running: Whether the tap is recording now.
        samples: Every sample collected.
        dropped: Samples lost because a buffer was full or none was free.
        untracked: Samples ignored because too many addresses were already tracked.
        tracked: How many object addresses are tracked.
        objects: The most sampled objects, most first.
    """

    rate: int
    running: bool
    samples: int
    dropped: int
    untracked: int
    tracked: int
    objects: list[ObjectRow]

def start(rate: int = 64) -> None:
    """Start sampling calls to ``_Py_DecRefShared``, 1 in `rate`.

    Call it while the process has one thread. x86-64 only for now.

    Args:
        rate: Sample 1 call in this many, on average.

    Raises:
        RuntimeError: The tap can't start; the message is the reason. Nothing in the
            process was changed.
    """

def stop() -> bool:
    """Stop recording and collect what is still buffered.

    Returns:
        True if the tap was running.
    """

def snapshot(limit: int = 256) -> Snapshot:
    """Return what the tap has seen so far.

    Args:
        limit: The most objects to return.

    Returns:
        The totals and the most sampled objects.
    """
