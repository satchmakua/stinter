"""The fix catalogue: what to do about a finding (DESIGN.md §6.4).

Each fix says when it applies, and none is offered where it can't work. Making an
object immortal from Python is never offered: it leaks the object, and it is what the
`try` experiment uses to measure a fix, nothing more.

This is the part of the catalogue a finding in pure Python code needs: a copy per
thread (with items of its own, when the threads fight over a container's items), a
thread-local handle, and what to do when C code takes the references.
"""

from dataclasses import dataclass

from stinter.resolve import Resolved

COPY_PER_THREAD = "copy-per-thread"
"""The fix that gives each thread its own object."""

OWN_ITEMS = "own-items"
"""The fix that gives each thread its own copy of a container, with new items: a plain
copy would hold the same items, and the items are what the threads fight over."""

# Item types a typed array can hold, by the array's type code. Reading from an array
# makes a new object each time, owned by the thread that reads.
_ARRAY_CODES = {"float": "d", "int": "q"}

THREAD_LOCAL_HANDLE = "thread-local-handle"
"""The fix that keeps one object and hands each thread a handle to it."""

BORROWED_REFERENCE = "borrowed-reference"
"""The fix for C code that takes and drops a reference on every call: borrow it there,
or report it to whoever owns that code."""

_BYTECODE_PREFIX = "_TAIL_CALL_"
_EVAL_LOOP = "_PyEval_EvalFrameDefault"


@dataclass(frozen=True, slots=True)
class Advice:
    """What the report says under a finding.

    Attributes:
        why: What is happening, in one sentence.
        fix: The first thing to try.
        alternative: What to do when the first fix isn't possible, or None when no
            other fix applies.
        note: A remark on who takes the references, or None when the program's own
            bytecode does.
        ids: The catalogue's names for the fixes offered, in the order they are given.
            They are what a saved report records, so they never change meaning.
    """

    why: str
    fix: str
    alternative: str | None
    note: str | None
    ids: tuple[str, ...]


def bytecode_operation(caller: str | None) -> str | None:
    """Name the bytecode operation an interpreter-loop function runs.

    The interpreter's own loop is C too, but a reference dropped there was dropped by
    the program's bytecode, not by a C function someone could change.

    Args:
        caller: A C function's name, or None.

    Returns:
        The operation, such as ``COMPARE_OP``; an empty string for the interpreter
        loop when the operation isn't known; None when `caller` is not the
        interpreter loop.
    """
    if caller is None:
        return None
    if caller.startswith(_BYTECODE_PREFIX):
        return caller.removeprefix(_BYTECODE_PREFIX)
    return "" if caller == _EVAL_LOOP else None


def name_of(found: Resolved) -> str | None:
    """Find what the program calls a finding: its global, or the argument it was handed in.

    Args:
        found: The finding.

    Returns:
        The name, or None when it has none.
    """
    if found.holders:
        return found.holders[0].name
    for handed in found.handed:
        if handed.argument and "[" not in handed.argument:
            return handed.argument
    return None


def own_items(found: Resolved, name: str | None) -> Advice:
    """Advise on a container whose items the threads fight over.

    Args:
        found: The finding: a list, tuple or dict, its items as its fields.
        name: What the program calls it.

    Returns:
        A copy per thread with items of its own. A thread-local handle is not offered:
        the items would still be read, and counted, through it.
    """
    kinds = {field.type_name for field in found.fields}
    code = _ARRAY_CODES.get(next(iter(kinds))) if len(kinds) == 1 else None
    copied = (
        ""
        if name is None
        else f" ({name}.copy())"
        if found.type_name == "dict"
        else f" ({name}[:])"
    )
    plain = f"A plain copy{copied} holds the same items."
    if code is not None and name is not None and found.type_name in ("list", "tuple"):
        fix = (
            f"Give each thread its own copy with its own items: array.array({code!r}, {name}) "
            f"inside the thread function. {plain}"
        )
    else:
        fix = (
            "Give each thread its own copy with its own items, made inside the thread "
            f"function. {plain}"
        )
    return Advice(
        why=(
            "Threads that don't own them take and drop references to this "
            f"{found.type_name}'s items at the line above, so all {found.threads} "
            "threads write the same counters."
        ),
        fix=fix,
        alternative=None,
        note=None,
        ids=(OWN_ITEMS,),
    )


def advise(found: Resolved) -> Advice:
    """Choose what to say about a finding.

    Args:
        found: The finding.

    Returns:
        The explanation, the fix to try first, the alternative, a note when C code
        other than the interpreter's loop takes the references, and the fixes' names.
    """
    threads = found.threads
    name = name_of(found)
    if found.fields and all(
        field.attribute and field.attribute.startswith("[") for field in found.fields
    ):
        return own_items(found, name)
    if found.fields:
        why = (
            "Threads that don't own them take and drop references to this object's "
            f"fields at the line above, so all {threads} threads write the same counters."
        )
    else:
        why = (
            "Threads that don't own it take and drop references to this object at the "
            f"line above, so all {threads} threads write the same counter."
        )
    caller = found.lines[0].caller if found.lines else None
    note = None
    if caller is not None and bytecode_operation(caller) is None:
        note = (
            f"The references are taken inside C ({caller}), not by your Python code. "
            "If that function is CPython's and a copy per thread isn't possible, this "
            "is worth reporting to CPython."
        )
    return Advice(
        why=why,
        fix=(
            f"Give each thread its own: create the {found.type_name} inside the thread "
            "function, or pass a fresh one to each thread."
        ),
        alternative=(
            f"Keep one, and hand each thread a ft_utils.local.LocalWrapper({name or 'the object'})."
        ),
        note=note,
        ids=(
            (COPY_PER_THREAD, THREAD_LOCAL_HANDLE, BORROWED_REFERENCE)
            if note
            else (COPY_PER_THREAD, THREAD_LOCAL_HANDLE)
        ),
    )
