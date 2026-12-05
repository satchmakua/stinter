"""Type stubs for the tap, the native extension built from ``rust/tap``."""

from typing import Final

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
