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


ALONE = replace(PARTIAL, fields=())
IN_A_CLASS = (Holder("__main__", "Color.RED", "/w/app.py", 3, kind="class attribute"),)


def every_kind() -> list[Resolved]:
    return [
        PARTIAL,
        replace(PARTIAL, fields=(), holders=(), lines=()),
        replace(ALONE, type_name="str"),
        *(replace(ALONE, role=role) for role in ("class", "function", "module", "code")),
        replace(ALONE, role="made in C", extension="fastlib._core"),
        replace(ALONE, role="made in C, collected", extension="fastlib._core"),
        replace(PARTIAL, type_name="list", fields=items("float")),
        replace(ALONE, role="built-in function"),
        replace(ALONE, type_name="staticmethod", role="descriptor", holders=IN_A_CLASS),
        replace(ALONE, type_name="app.Color", role="class value", holders=IN_A_CLASS),
    ]


def test_no_advice_ever_says_to_make_an_object_immortal_from_python() -> None:
    for found in every_kind():
        advice = fixes.advise(found)
        text = " ".join(filter(None, (advice.why, advice.fix, advice.alternative, advice.note)))
        if found.role == "made in C":
            # The one row that may: the extension's own C code, as it creates the object.
            assert (
                "If you maintain fastlib._core: make it immortal right after creating it, in C, "
                "with PyUnstable_SetImmortal(obj)"
            ) in text
            assert "sys." not in text
        else:
            assert "immortal" not in text.lower()


def test_each_row_is_offered_in_its_situation_and_nowhere_else() -> None:
    offered = [fixes.advise(found).ids for found in every_kind()]
    assert offered == [
        # A partial whose fields C code takes: a copy, a handle, and the C caller's note.
        ("copy-per-thread", "thread-local-handle", "borrowed-reference"),
        ("copy-per-thread", "thread-local-handle"),
        ("intern",),
        *[("borrowed-reference",)] * 4,
        ("immortal-at-creation", "thread-local-handle"),
        ("deferred-refcount", "thread-local-handle"),
        ("own-items",),
        ("borrowed-reference",),
        ("python-3.15", "read-once"),
        ("read-once", "python-3.15"),
    ]
    rows = [row for ids in offered for row in ids]
    for once in ("intern", "immortal-at-creation", "deferred-refcount", "own-items"):
        assert rows.count(once) == 1, once


def test_a_string_is_interned() -> None:
    advice = fixes.advise(replace(ALONE, type_name="str"))
    assert advice.fix == (
        "Intern it where it is built: sys.intern(SHARED). The free-threaded build never "
        "changes the count of an interned string."
    )
    assert (advice.alternative, advice.ids) == (None, ("intern",))
    # A string among a container's items is the container's to fix.
    assert fixes.advise(replace(PARTIAL, type_name="str")).ids != ("intern",)


@pytest.mark.parametrize(
    ("caller", "by"),
    [
        ("partial_vectorcall", "C code (partial_vectorcall)"),
        ("_TAIL_CALL_LOAD_ATTR", "the interpreter's LOAD_ATTR"),
        ("_PyEval_EvalFrameDefault", "the interpreter's loop"),
        (None, "C code"),
    ],
)
def test_a_function_or_class_was_counted_by_c_code(caller: str | None, by: str) -> None:
    found = replace(ALONE, role="function", lines=(replace(LINE, caller=caller),))
    advice = fixes.advise(found)
    assert advice.why == (
        "CPython already defers reference counting for a function, so your Python code "
        f"takes no counted references to it; {by} took these, from all 16 threads."
    )
    assert advice.fix.startswith("If that C code is yours, use a borrowed reference")
    assert advice.ids == ("borrowed-reference",)


def test_an_object_made_in_c_is_fixed_where_it_is_created() -> None:
    collected = fixes.advise(replace(ALONE, role="made in C, collected", extension="fastlib"))
    assert collected.fix == (
        "If you maintain fastlib: turn on deferred reference counting for it soon after "
        "creating it, with PyUnstable_Object_EnableDeferredRefcount(obj) (3.14 and later), "
        "for example in its tp_new."
    )
    assert (
        collected.alternative
        == "Keep one, and hand each thread a ft_utils.local.LocalWrapper(SHARED)."
    )
    assert collected.ids == ("deferred-refcount", "thread-local-handle")
    assert fixes.advise(replace(ALONE, role="made in C")).ids == (
        "immortal-at-creation",
        "thread-local-handle",
    )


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


def test_a_descriptor_a_class_holds_is_fixed_by_3_15_before_it() -> None:
    advice = fixes.advise(every_kind()[-2])
    assert advice.why.startswith("Color.RED sits in a class, and every lookup that goes")
    assert advice.fix == (
        "Run it on CPython 3.15, which gives every function and descriptor in a class body "
        "deferred reference counting when the class is made, so the lookups write no count "
        "(https://github.com/python/cpython/blob/v3.15.2/Objects/typeobject.c#L4911-L4919)."
    )


def test_a_value_a_class_holds_is_read_once_into_a_local() -> None:
    advice = fixes.advise(every_kind()[-1])
    assert advice.fix == (
        "Read it once into a local, outside the loop (red = Color.RED), and use the local "
        "inside: using a local takes no counted reference."
    )
    assert "v3.14.10/Python/specialize.c#L1557-L1566" in advice.why
    assert advice.alternative is not None
    assert advice.alternative.startswith("Run it on CPython 3.15, which specialises")
    assert "v3.15.2/Python/specialize.c#L1212-L1240" in advice.alternative


def test_a_class_s_descriptor_is_the_class_s_even_with_a_hot_field() -> None:
    staticmethod_ = replace(PARTIAL, type_name="staticmethod", role="descriptor")
    assert fixes.advise(staticmethod_).ids == ("python-3.15", "read-once")
    assert fixes.advise(replace(staticmethod_, role="class value")).ids == (
        "read-once",
        "python-3.15",
    )


def test_a_built_in_function_is_cpython_s_own() -> None:
    advice = fixes.advise(replace(ALONE, role="built-in function"))
    assert advice.why.startswith("CPython made this function in C, and C code ")
    assert "defers" not in advice.why


@pytest.mark.parametrize(
    ("name", "local"), [("Color.RED", "red"), ("SHARED", "shared"), ("Box.__new__", "__new__")]
)
def test_local_name(name: str, local: str) -> None:
    assert fixes.local_name(name) == local
