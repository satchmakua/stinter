"""Load the tap into the interpreter that runs the profiled program.

This is the only module that imports the tap (DESIGN.md §5): everything else asks
through here, so the native code has one door. Today the tap only looks, and this
module only relays what it sees. Starting the sampler and running the program under
it are built on top of this.
"""

from dataclasses import dataclass

from stinter import _tap

HOOK_TARGET = "_Py_DecRefShared"
"""The interpreter function the sampler hooks: the shared reference-count decrement."""

IMMORTALIZER = "_Py_SetImmortal"
"""The interpreter function the immortal experiment calls (DESIGN.md §6.5)."""

ENTRY_BYTES = 20
"""How many of a function's first bytes to show: enough for the instructions a patch displaces."""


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
