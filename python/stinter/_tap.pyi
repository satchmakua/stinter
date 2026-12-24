"""Type stubs for the tap, the native extension built from ``rust/tap``."""

from typing import Final, Literal, TypedDict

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
        reused: Whether two samples saw different types here, so the address stood for
            more than one object over the run.
        sites: Where the calls came from, most first: the code object's address, the
            offset in bytes of the frame's current instruction in its bytecode (None
            when unknown), the C return address, the sampled calls, and how many
            threads made them.
    """

    address: int
    type: int
    samples: int
    threads: int
    cycles: int
    median_cycles: int
    windows: int
    overlap_windows: int
    reused: bool
    sites: list[tuple[int, int | None, int, int, int]]

class Snapshot(TypedDict):
    """What the tap has seen so far.

    Attributes:
        rate: The sampling rate, 1 call in this many; 0 if the tap never started.
        running: Whether the tap is recording now.
        samples: Every sample collected.
        dropped: Samples lost because a buffer was full or none was free.
        untracked: Samples ignored because too many addresses were already tracked.
        preempted: Samples that took longer than 50 µs, so their thread lost its
            processor partway. They count as calls; their time is left out.
        tracked: How many object addresses are tracked.
        threads: How many distinct threads were sampled at least once.
        uncontended_cycles: The ticks one decrement typically takes with nobody else on
            the object, timed at start the way a sample is; 0 if the tap never started.
            The median on x86-64, a whole number. The mean on aarch64, where the
            counter can be too coarse for a median, so it may be a fraction of a tick.
        timer_cycles: The ticks the timing itself adds to a sample, summed up the same
            way.
        calibration_calls: How many decrements the calibration timed.
        cpu_seconds: The CPU time all the process's threads used from start to stop,
            or to now while the tap runs.
        ticks_per_second: How many time stamp ticks one second took over that span.
        objects: The most sampled objects, most first.
    """

    rate: int
    running: bool
    samples: int
    dropped: int
    untracked: int
    preempted: int
    tracked: int
    threads: int
    uncontended_cycles: float
    timer_cycles: float
    calibration_calls: int
    cpu_seconds: float
    ticks_per_second: float
    objects: list[ObjectRow]

class PlannedPatch(TypedDict):
    """The patch as it would be written.

    Attributes:
        address: The first byte the patch replaces.
        replaced: The bytes there now.
        jump: The jump that would take their place.
        page: The nearby page the jump leads to.
    """

    address: int
    replaced: bytes
    jump: bytes
    page: int

class Examination(TypedDict):
    """What the tap found when it checked everything `start` checks and wrote nothing.

    Attributes:
        threads: The threads the process has now, or None when they can't be counted.
            The patch needs exactly one.
        problem: The first interpreter internal that is missing or not as expected,
            or None.
        patch: The patch, worked out and not written; None when it can't be.
        patch_refusal: Why the function's entry can't be patched, or None.
        code_pages: Whether the system lets a page of code be changed and run again,
            tried on a private copy of the function's page: ``"changeable"``,
            ``"refused"``, or ``"unknown"`` when no copy could be mapped.
        code_pages_step: When refused, the step that failed, to finish "making a page
            of code ...".
        code_pages_errno: When refused, the ``errno`` the system gave.
        ticks_per_second: How many ticks the counter makes in a second; 0 when the
            function couldn't be found to time.
        uncontended_cycles: The ticks an uncontended decrement takes, as `Snapshot`
            has it.
        timer_cycles: The ticks the timing alone takes.
        calibration_calls: How many decrements were timed; 0 when none could be.
        inline_copies: The functions of the interpreter's file, other than the hooked
            one, that hold a copy of the decrement's loop, each with how many
            compare-and-swaps in it have the shape; None when the file wasn't read.
        inline_functions: How many functions were read.
        inline_unread: Why the file wasn't read; None when it was, and when a `problem`
            stopped the look before it.
    """

    threads: int | None
    problem: str | None
    patch: PlannedPatch | None
    patch_refusal: str | None
    code_pages: Literal["changeable", "refused", "unknown"]
    code_pages_step: str | None
    code_pages_errno: int | None
    ticks_per_second: float
    uncontended_cycles: float
    timer_cycles: float
    calibration_calls: int
    inline_copies: list[tuple[str, int]] | None
    inline_functions: int
    inline_unread: str | None

def examine() -> Examination:
    """Check everything `start` checks and work the patch out, writing nothing.

    The nearby page is built and unmapped again, and the function is never touched.

    Returns:
        What was found.

    Raises:
        RuntimeError: The tap has already been started in this process, so the
            function is no longer as the interpreter built it.
    """

def function_at(address: int) -> str | None:
    """Name the C function whose machine code holds an address.

    The first call for a file reads its whole symbol table; use it when writing a
    report, not while the program is being sampled.

    Args:
        address: An address inside a loaded file's code, such as a return address.

    Returns:
        The function's name, or None when no known function covers the address.
    """

def immortalize(thing: object) -> None:
    """Make an object immortal: its reference count never changes again and it is never freed.

    Calls the interpreter's internal ``_Py_SetImmortal``. For the immortal experiment
    only. Call it while no other thread can reach the object.

    Args:
        thing: The object.

    Raises:
        RuntimeError: The interpreter doesn't export ``_Py_SetImmortal``. The object is
            left as it was.
    """

def start(rate: int = 64, pin: str = "harmless") -> None:
    """Start sampling calls to ``_Py_DecRefShared``, 1 in `rate`.

    Call it while the process has one thread. Built on x86-64 and aarch64 only.

    Args:
        rate: Sample 1 call in this many, on average.
        pin: Which of the objects sampled often from several threads to keep alive
            until `take_pinned` hands them over: ``"harmless"`` (only those a pin can't
            change the behaviour of), ``"any"`` or ``"never"``.

    Raises:
        RuntimeError: The tap can't start; the message is the reason. Nothing in the
            process was changed.
        ValueError: `pin` is some other word.
    """

def stop() -> bool:
    """Stop recording and collect what is still buffered.

    Returns:
        True if the tap was running.
    """

def take_pinned() -> dict[int, object]:
    """Return the objects pinned since the last call, keyed by address.

    Returns:
        Each pinned object under the address the tap sampled it at. The tap took a
        reference to each while it was certainly alive, so these are the objects the
        samples were about; no other address in a snapshot may be turned into one.
    """

def snapshot(limit: int = 256) -> Snapshot:
    """Return what the tap has seen so far.

    Args:
        limit: The most objects to return.

    Returns:
        The totals and the most sampled objects.
    """
