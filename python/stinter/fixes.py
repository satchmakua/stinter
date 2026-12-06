"""The fix catalogue: what to do about a finding (DESIGN.md §6.4).

Each fix says when it applies, and none is offered where it can't work. Making an
object immortal from Python is never offered: it leaks the object, and it is what the
`try` experiment uses to measure a fix, nothing more.

The rows, first that applies wins: a container fought over through its items gets a
copy with items of its own; a string, `sys.intern`; a class, function, module or code
object, whose references Python code doesn't count, a word about the C code that took
them; an object a compiled extension made, what its author can do when creating it; and
anything else a copy per thread or a thread-local handle, with a note when C code took
the references.
"""

from dataclasses import dataclass

from stinter.resolve import (
    CLASS,
    CODE,
    FUNCTION,
    MADE_IN_C,
    MADE_IN_C_COLLECTED,
    MODULE,
    Resolved,
)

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

INTERN = "intern"
"""The fix for a string built at run time: intern it, and its count is never changed."""

IMMORTAL_AT_CREATION = "immortal-at-creation"
"""The fix an extension's author can make for an object its C code creates and never
frees: `PyUnstable_SetImmortal` right after creating it. Done in C at creation, by the
code that owns the object, unlike the `try` experiment."""

DEFERRED_REFCOUNT = "deferred-refcount"
"""The fix an extension's author can make for a collected object its C code creates:
`PyUnstable_Object_EnableDeferredRefcount` soon after creating it."""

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


def _object_why(found: Resolved) -> str:
    """Say what is happening to an object whose own count the threads write.

    Args:
        found: The finding.

    Returns:
        One sentence.
    """
    return (
        "Threads that don't own it take and drop references to this object at the line "
        f"above, so all {found.threads} threads write the same counter."
    )


def interned(found: Resolved, name: str | None) -> Advice:
    """Advise on a string the threads fight over.

    Args:
        found: The finding: a ``str``.
        name: What the program calls it.

    Returns:
        `sys.intern` where the string is built.
    """
    called = name or "the string"
    return Advice(
        why=_object_why(found),
        fix=(
            f"Intern it where it is built: sys.intern({called}). The free-threaded build "
            "never changes the count of an interned string."
        ),
        alternative=None,
        note=None,
        ids=(INTERN,),
    )


def counted_by_c(found: Resolved, role: str) -> Advice:
    """Advise on a class, function, module or code object the threads fight over.

    CPython defers reference counting for these, so references from Python frames are
    not counted (DESIGN.md §6.4); the counted ones came from C code.

    Args:
        found: The finding.
        role: Which of the four it is.

    Returns:
        A borrowed reference in that C code, or a report to CPython when it is CPython's.
    """
    caller = found.lines[0].caller if found.lines else None
    operation = bytecode_operation(caller)
    if caller is None:
        by = "C code"
    elif operation is None:
        by = f"C code ({caller})"
    else:
        by = f"the interpreter's {operation or 'loop'}"
    return Advice(
        why=(
            f"CPython already defers reference counting for a {role}, so your Python code "
            f"takes no counted references to it; {by} took these, from all "
            f"{found.threads} threads."
        ),
        fix=(
            "If that C code is yours, use a borrowed reference on its hot path. If it is "
            "CPython's, this is worth reporting to CPython with this report."
        ),
        alternative=None,
        note=None,
        ids=(BORROWED_REFERENCE,),
    )


def made_in_c(found: Resolved, name: str | None) -> Advice:
    """Advise on an object whose type a compiled extension module defines.

    Args:
        found: The finding.
        name: What the program calls it.

    Returns:
        What the extension's author can do when creating it, and a thread-local handle
        for the program in the meantime.
    """
    extension = found.extension or "the extension"
    if found.role == MADE_IN_C_COLLECTED:
        fix = (
            f"If you maintain {extension}: turn on deferred reference counting for it soon "
            "after creating it, with PyUnstable_Object_EnableDeferredRefcount(obj) (3.14 "
            "and later), for example in its tp_new."
        )
        first = DEFERRED_REFCOUNT
    else:
        fix = (
            f"If you maintain {extension}: make it immortal right after creating it, in C, "
            "with PyUnstable_SetImmortal(obj) (3.15; on 3.14 through pythoncapi-compat). "
            "Its count then never changes."
        )
        first = IMMORTAL_AT_CREATION
    return Advice(
        why=_object_why(found),
        fix=fix,
        alternative=(
            f"Keep one, and hand each thread a ft_utils.local.LocalWrapper({name or 'the object'})."
        ),
        note=None,
        ids=(first, THREAD_LOCAL_HANDLE),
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
    if not found.fields:
        if found.type_name == "str":
            return interned(found, name)
        if found.role in (CLASS, FUNCTION, MODULE, CODE):
            return counted_by_c(found, found.role)
        if found.role in (MADE_IN_C, MADE_IN_C_COLLECTED):
            return made_in_c(found, name)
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
