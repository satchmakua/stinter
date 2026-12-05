"""Load the tap into the interpreter that runs the profiled program.

This is the only module that imports the tap (DESIGN.md §5): everything else asks
through here, so the native code has one door. It looks symbols up for `doctor`, and
starts and stops the sampler. Running a whole program under the sampler is built on
top of this.
"""

from dataclasses import dataclass
from typing import TYPE_CHECKING

from stinter import _tap

if TYPE_CHECKING:
    from stinter._tap import Snapshot

HOOK_TARGET = "_Py_DecRefShared"
"""The interpreter function the sampler hooks: the shared reference-count decrement."""

IMMORTALIZER = "_Py_SetImmortal"
"""The interpreter function the immortal experiment calls (DESIGN.md §6.5)."""

ENTRY_BYTES = 20
"""How many of a function's first bytes to show: enough for the instructions a patch displaces."""

DEFAULT_RATE = 64
"""Sample 1 call in this many unless told otherwise (DESIGN.md §4.2)."""


class TapRefused(Exception):
    """The tap wouldn't start. The message says why; the program can still run, unprofiled."""


@dataclass(frozen=True, slots=True)
class Symbol:
    """What the tap found for one interpreter function.

    Attributes:
        name: The symbol's name.
        address: Where it is loaded in this process, or None when the interpreter
            doesn't export it.
        entry: The first bytes of its machine code, or None when it wasn't found.
    """

    name: str
    address: int | None
    entry: bytes | None

    @property
    def found(self) -> bool:
        """True when the interpreter exports the symbol."""
        return self.address is not None


def probe(name: str) -> Symbol:
    """Look up one interpreter function through the tap, changing nothing.

    Args:
        name: The symbol's name, such as `HOOK_TARGET`.

    Returns:
        The symbol's address and first bytes, both None when it isn't exported.
    """
    return Symbol(
        name=name,
        address=_tap.symbol_address(name),
        entry=_tap.entry_bytes(name, ENTRY_BYTES),
    )


def start(rate: int = DEFAULT_RATE, *, pin: bool = True) -> None:
    """Start sampling the interpreter's shared reference-count decrements.

    Call it before the program starts any thread: the tap patches the interpreter only
    while the process has one.

    Args:
        rate: Sample 1 call in this many, on average.
        pin: Keep the objects sampled most alive until `take_pinned`, so they can be
            named (DESIGN.md §4.4).

    Raises:
        TapRefused: The tap can't start here. Nothing in the process was changed
            (DESIGN.md §6.7).
    """
    begin = getattr(_tap, "start", None)
    if begin is None:
        raise TapRefused("The tap can't patch this processor's machine code yet; x86-64 only.")
    try:
        begin(rate, pin)
    except RuntimeError as reason:
        message = str(reason)
        raise TapRefused(message[:1].upper() + message[1:] + ".") from None


def stop() -> bool:
    """Stop sampling and collect what is still buffered.

    Returns:
        True if the sampler was running.
    """
    end = getattr(_tap, "stop", None)
    return end() if end is not None else False


def take_pinned() -> dict[int, object]:
    """Return the objects the sampler pinned since the last call, keyed by address.

    Returns:
        The pinned objects. These are the only addresses in a snapshot that may be
        treated as objects: the sampler has held a reference to each since it was
        sampled (DESIGN.md §4.4).
    """
    take = getattr(_tap, "take_pinned", None)
    return take() if take is not None else {}


def function_at(address: int) -> str | None:
    """Name the C function whose machine code holds an address.

    Args:
        address: A return address from a snapshot's call sites.

    Returns:
        The function's name, or None when the symbol tables don't cover the address.
    """
    return _tap.function_at(address)


def snapshot(limit: int = 256) -> Snapshot:
    """Return what the sampler has seen so far.

    Args:
        limit: The most objects to return, most sampled first.

    Returns:
        The totals and the per-object rows. Addresses are numbers; nothing here turns
        one back into an object (DESIGN.md §4.4).
    """
    return _tap.snapshot(limit)
