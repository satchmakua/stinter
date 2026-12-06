"""What the report advises for a finding."""

from dataclasses import replace

import pytest

from stinter import fixes
from stinter.handoff import Handed
from stinter.resolve import Field, Holder, Line, Resolved

LINE = Line(
    file="/work/partial_toy.py",
    line=30,
    function="worker",
    text="fn(2)",
    caller="partial_vectorcall",
    samples=5000,
    threads=16,
)
PARTIAL = Resolved(
    address=0x1000,
    type_name="functools.partial",
    look="functools.partial(<function f>, 1)",
    holders=(Holder(module="__main__", name="SHARED", file="/work/partial_toy.py", line=19),),
    fields=(Field(attribute="args", type_name="tuple", look="(1,)", samples=1700),),
    lines=(LINE,),
    samples=5000,
    threads=16,
    windows=100,
    overlap_windows=99,
    cycles=2_000_000,
    median_cycles=412,
)


@pytest.mark.parametrize(
    ("caller", "operation"),
    [
        ("_TAIL_CALL_COMPARE_OP", "COMPARE_OP"),
        ("_TAIL_CALL_CALL_METHOD_DESCRIPTOR_FAST", "CALL_METHOD_DESCRIPTOR_FAST"),
        ("_PyEval_EvalFrameDefault", ""),
        ("partial_vectorcall", None),
        (None, None),
    ],
)
def test_bytecode_operation(caller: str | None, operation: str | None) -> None:
    assert fixes.bytecode_operation(caller) == operation


def test_advice_for_an_object_whose_fields_c_code_takes() -> None:
    advice = fixes.advise(PARTIAL)
    assert advice.why == (
        "Threads that don't own them take and drop references to this object's fields at "
        "the line above, so all 16 threads write the same counters."
    )
    assert advice.fix == (
        "Give each thread its own: create the functools.partial inside the thread function, "
        "or pass a fresh one to each thread."
    )
    assert advice.alternative == (
        "Keep one, and hand each thread a ft_utils.local.LocalWrapper(SHARED)."
    )
    assert advice.note == (
        "The references are taken inside C (partial_vectorcall), not by your Python code. "
        "If that function is CPython's and a copy per thread isn't possible, this is worth "
        "reporting to CPython."
    )
    assert advice.ids == ("copy-per-thread", "thread-local-handle", "borrowed-reference")


def test_advice_for_an_object_the_bytecode_drops() -> None:
    by_bytecode = replace(
        PARTIAL,
        type_name="dict",
        holders=(),
        fields=(),
        lines=(replace(LINE, caller="_TAIL_CALL_COMPARE_OP"),),
        threads=8,
    )
    advice = fixes.advise(by_bytecode)
    assert advice.why == (
        "Threads that don't own it take and drop references to this object at the line "
        "above, so all 8 threads write the same counter."
    )
    assert "create the dict inside the thread function" in advice.fix
    assert advice.alternative is not None
    assert advice.alternative.endswith("LocalWrapper(the object).")
    # The program's own bytecode dropped the references: nothing to say about C.
    assert advice.note is None
    assert advice.ids == ("copy-per-thread", "thread-local-handle")
    assert fixes.advise(replace(by_bytecode, lines=())).note is None


def test_no_advice_ever_says_to_make_an_object_immortal() -> None:
    for found in (PARTIAL, replace(PARTIAL, fields=(), holders=(), lines=())):
        advice = fixes.advise(found)
        text = " ".join(filter(None, (advice.why, advice.fix, advice.alternative, advice.note)))
        assert "immortal" not in text.lower()


def items(*kinds: str) -> tuple[Field, ...]:
    return tuple(
        Field(attribute=f"[{index}]", type_name=kind, look=None, samples=100)
        for index, kind in enumerate(kinds)
    )


QUERY = replace(
    PARTIAL,
    type_name="list",
    holders=(Holder(module="__main__", name="query_point", file=None, line=None),),
    fields=items("float", "float", "float"),
)


@pytest.mark.parametrize(
    ("found", "fix"),
    [
        (
            QUERY,
            "Give each thread its own copy with its own items: array.array('d', query_point) "
            "inside the thread function. A plain copy (query_point[:]) holds the same items.",
        ),
        (
            replace(QUERY, type_name="tuple", fields=items("int", "int")),
            "Give each thread its own copy with its own items: array.array('q', query_point) "
            "inside the thread function. A plain copy (query_point[:]) holds the same items.",
        ),
        (
            replace(QUERY, fields=items("float", "str")),
            "Give each thread its own copy with its own items, made inside the thread "
            "function. A plain copy (query_point[:]) holds the same items.",
        ),
        (
            replace(QUERY, type_name="dict", holders=(), fields=items("float")),
            "Give each thread its own copy with its own items, made inside the thread "
            "function. A plain copy holds the same items.",
        ),
        (
            replace(QUERY, type_name="dict", fields=items("float")),
            "Give each thread its own copy with its own items, made inside the thread "
            "function. A plain copy (query_point.copy()) holds the same items.",
        ),
    ],
)
def test_a_container_fought_over_through_its_items_needs_items_of_its_own(
    found: Resolved, fix: str
) -> None:
    advice = fixes.advise(found)
    assert advice.fix == fix
    assert advice.why == (
        f"Threads that don't own them take and drop references to this {found.type_name}'s "
        "items at the line above, so all 16 threads write the same counters."
    )
    assert (advice.alternative, advice.note, advice.ids) == (None, None, ("own-items",))


def test_an_object_handed_to_threads_is_called_by_its_argument() -> None:
    handed = Handed(file="/work/nearest.py", line=41, argument="query_point[1]", text=None)
    whole = replace(handed, argument="query_point")
    assert fixes.name_of(replace(QUERY, holders=(), handed=(handed, whole))) == "query_point"
    assert fixes.name_of(replace(QUERY, holders=(), handed=(handed,))) is None
    assert fixes.name_of(QUERY) == "query_point"
