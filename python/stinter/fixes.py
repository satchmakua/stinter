"""The fix catalogue: what to do about a finding (DESIGN.md §6.4).

Each fix says when it applies, and none is offered where it can't work. Making an
object immortal from Python is never offered: it leaks the object, and it is what the
`try` experiment uses to measure a fix, nothing more.

This is the part of the catalogue a finding in pure Python code needs: a copy per
thread, a thread-local handle, and what to do when C code takes the references.
"""

from dataclasses import dataclass

from stinter.resolve import Resolved

COPY_PER_THREAD = "copy-per-thread"
"""The fix that gives each thread its own object."""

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
        alternative: What to do when the first fix isn't possible.
        note: A remark on who takes the references, or None when the program's own
            bytecode does.
        ids: The catalogue's names for the fixes offered, in the order they are given.
            They are what a saved report records, so they never change meaning.
    """

    why: str
    fix: str
    alternative: str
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


def advise(found: Resolved) -> Advice:
    """Choose what to say about a finding.

    Args:
        found: The finding.

    Returns:
        The explanation, the fix to try first, the alternative, a note when C code
        other than the interpreter's loop takes the references, and the fixes' names.
    """
    threads = found.threads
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
    name = found.holders[0].name if found.holders else "the object"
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
        alternative=(f"Keep one, and hand each thread a ft_utils.local.LocalWrapper({name})."),
        note=note,
        ids=(
            (COPY_PER_THREAD, THREAD_LOCAL_HANDLE, BORROWED_REFERENCE)
            if note
            else (COPY_PER_THREAD, THREAD_LOCAL_HANDLE)
        ),
    )
