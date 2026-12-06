"""Turning addresses into names: the pure parts as tables, then the real thing on R1 and R2."""

import dis
import enum
import functools
import gc
import json
import platform
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from stinter import resolve
from stinter.handoff import HandOff
from stinter.interpreter import current, refusal

BENCH = Path(__file__).parent.parent / "bench"

needs_the_tap = pytest.mark.skipif(
    refusal(current()) is not None or platform.machine() != "x86_64",
    reason="needs free-threaded CPython 3.14 or 3.15 on Linux x86-64 with the GIL off",
)


def f(x: int) -> int:
    return x


class Plain:
    def __init__(self, held: object) -> None:
        self.held = held


class Slotted:
    __slots__ = ("held", "unset")

    def __init__(self, held: object) -> None:
        self.held = held


class Broken:
    def __repr__(self) -> str:
        raise RuntimeError("no")


class Outer:
    class Inner:
        pass


@pytest.mark.parametrize(
    ("kind", "name"),
    [
        (dict, "dict"),
        (functools.partial, "functools.partial"),
        (Outer.Inner, f"{__name__}.Outer.Inner"),
    ],
)
def test_type_name_reads_the_way_a_person_writes_it(kind: type, name: str) -> None:
    assert resolve.type_name(kind) == name


def test_look_is_short_and_leaves_addresses_out() -> None:
    assert resolve.look(functools.partial(f, 1)) == "functools.partial(<function f>, 1)"
    assert resolve.look((1,)) == "(1,)"
    assert resolve.look({}) == "{}"

    long = resolve.look("x" * 500)
    assert len(long) == resolve.LOOK_LIMIT
    assert long.endswith("...")

    # A million items never get printed, and a repr that raises doesn't stop the report.
    assert len(resolve.look(list(range(1_000_000)))) <= resolve.LOOK_LIMIT
    assert "Broken" in resolve.look(Broken())


MODULE_SOURCE = """\
import os
SHARED = object()

def rebind():
    global SHARED
    SHARED = None

class Holder:
    SHARED = 3

SHARED = 4
"""


def test_stores_finds_the_lines_that_bind_a_global() -> None:
    code = compile(MODULE_SOURCE, "m.py", "exec")
    # The module's own statements first, then the function's `global` assignment; the
    # class attribute of the same name is not the global.
    assert resolve.stores(code, "SHARED") == [2, 11, 6]
    assert resolve.stores(code, "os") == [1]
    assert resolve.stores(code, "rebind") == [4]
    assert resolve.stores(code, "missing") == []


def test_global_holders_names_the_module_the_global_and_its_line(tmp_path: Path) -> None:
    thing = object()
    source = tmp_path / "program.py"
    source.write_text("import os\n\nSHARED = make()\n")
    program = ModuleType("__main__")
    program.__file__ = str(source)
    program.SHARED = thing  # type: ignore[attr-defined]
    library = ModuleType("alibrary")
    library.alias = thing  # type: ignore[attr-defined]
    library.other = object()  # type: ignore[attr-defined]
    bystander = ModuleType("bystander")

    holders = resolve.global_holders(
        thing, {"bystander": bystander, "alibrary": library, "__main__": program}
    )
    assert holders == [
        resolve.Holder(module="__main__", name="SHARED", file=str(source), line=3),
        resolve.Holder(module="alibrary", name="alias", file=None, line=None),
    ]
    assert resolve.global_holders(object(), {"__main__": program}) == []


def test_attribute_of_names_the_attribute_that_holds_an_object() -> None:
    partial = functools.partial(f, 1)
    assert resolve.attribute_of(partial, partial.func) == "func"
    assert resolve.attribute_of(partial, partial.args) == "args"
    assert resolve.attribute_of(partial, partial.keywords) == "keywords"

    held = object()
    assert resolve.attribute_of(Plain(held), held) == "held"
    assert resolve.attribute_of(Slotted(held), held) == "held"
    assert resolve.attribute_of(Plain(held), object()) is None
    assert resolve.attribute_of([held], held) is None


def test_parents_leaves_containers_and_namespaces_out() -> None:
    held = object()
    owner = Plain(held)
    slotted = Slotted(held)
    in_a_list = [held]
    found = resolve.parents(held)
    assert slotted in found
    assert in_a_list not in found
    assert all(not isinstance(parent, (dict, list, tuple)) for parent in found)
    assert slotted not in resolve.parents(held, ignore=[id(slotted)])
    del owner


HERE = frozenset({("a.py", 30)})
THERE = frozenset({("a.py", 99)})


@pytest.mark.parametrize(
    ("referrers", "lines", "expected"),
    [
        # R1: three sampled fields of one partial that was never sampled itself.
        (
            {1: [100], 2: [100], 3: [100]},
            {1: HERE, 2: HERE, 3: HERE},
            {100: [1, 2, 3]},
        ),
        # One sampled object under an unsampled one stays its own finding.
        ({1: [100]}, {1: HERE}, {}),
        # Two under one, but dropped at different lines: unrelated.
        ({1: [100], 2: [100]}, {1: HERE, 2: THERE}, {}),
        # A sampled object adopts the sampled object it refers to, at the same line.
        ({2: [1]}, {1: HERE, 2: HERE}, {1: [2]}),
        # ... and not one dropped somewhere else.
        ({2: [1]}, {1: HERE, 2: THERE}, {}),
        # Two candidates: the one that would adopt more wins, and each is adopted once.
        (
            {1: [100, 200], 2: [100, 200], 3: [200]},
            {1: HERE, 2: HERE, 3: HERE},
            {200: [1, 2, 3]},
        ),
        # Two sampled objects that refer to each other: one adopts, the other is adopted.
        ({1: [2], 2: [1]}, {1: HERE, 2: HERE}, {2: [1]}),
        ({}, {}, {}),
    ],
)
def test_group(
    referrers: dict[int, list[int]],
    lines: dict[int, frozenset[tuple[str, int]]],
    expected: dict[int, list[int]],
) -> None:
    assert resolve.group(referrers, lines) == expected


def measured(text: str) -> int:
    return len(text)


def call_site() -> int:
    return measured("abc")


def test_touched_turns_call_sites_into_source_lines() -> None:
    code = call_site.__code__
    offset = next(
        instruction.offset
        for instruction in dis.get_instructions(call_site)
        if instruction.opname.startswith("CALL")
    )
    sites: list[resolve.Site] = [
        (id(code), offset, 0xCA11, 5, 2),
        (id(code), offset, 0xCA12, 7, 3),
        (0xDEAD, offset, 0xCA11, 100, 8),  # a code object that is gone
        (id(code), None, 0xCA11, 100, 8),  # an instruction that couldn't be placed
        (id(code), 10_000, 0xCA11, 100, 8),  # past the end of the bytecode
    ]
    found = resolve.touched(sites, {id(code): code}, lambda address: f"c_function_{address:x}")
    assert found == (
        resolve.Line(
            file=__file__,
            line=code.co_firstlineno + 1,
            function="call_site",
            text='measured("abc")',
            caller="c_function_ca12",
            samples=12,
            threads=3,
        ),
    )
    assert resolve.touched([], {}, lambda address: None) == ()


def test_live_code_and_types_find_what_is_alive() -> None:
    assert resolve.live_code()[id(call_site.__code__)] is call_site.__code__
    types = resolve.live_types()
    assert types[id(dict)] is dict
    assert types[id(Slotted)] is Slotted


def test_resolve_treats_only_named_addresses_as_objects() -> None:
    # A snapshot whose addresses have no object to speak for them: each gets a type name, found by
    # comparing numbers, and nothing at that address is ever looked at.
    snapshot: Any = {
        "objects": [
            {
                "address": 0x10,
                "type": id(dict),
                "samples": 500,
                "threads": 4,
                "cycles": 1000,
                "median_cycles": 2,
                "windows": 10,
                "overlap_windows": 10,
                "reused": False,
                "sites": [],
            },
            {
                "address": 0x20,
                "type": id(dict),
                "samples": 300,
                "threads": 4,
                "cycles": 1000,
                "median_cycles": 2,
                "windows": 10,
                "overlap_windows": 10,
                "reused": True,
                "sites": [],
            },
        ]
    }
    resolution = resolve.resolve(snapshot, {}, name_function=lambda address: None, modules={})
    assert resolution.objects == ()
    assert resolution.unnamed == (
        resolve.Unnamed(
            address=0x10,
            type_name="dict",
            lines=(),
            samples=500,
            threads=4,
            windows=10,
            overlap_windows=10,
            cycles=1000,
            median_cycles=2,
        ),
        resolve.Unnamed(
            address=0x20,
            type_name=None,
            lines=(),
            samples=300,
            threads=4,
            windows=10,
            overlap_windows=10,
            cycles=1000,
            median_cycles=2,
        ),
    )


def test_resolve_names_a_pinned_object_and_drops_one_whose_type_changed() -> None:
    shared = {"key": "value"}
    snapshot: Any = {
        "objects": [
            {
                "address": id(shared),
                "type": id(dict),
                "samples": 500,
                "threads": 4,
                "cycles": 1000,
                "median_cycles": 2,
                "windows": 10,
                "overlap_windows": 9,
                "reused": False,
                "sites": [],
            },
        ]
    }
    program = ModuleType("__main__")
    program.SHARED = shared  # type: ignore[attr-defined]
    resolution = resolve.resolve(
        snapshot, {id(shared): shared}, name_function=lambda address: None, modules={"m": program}
    )
    assert resolution.unnamed == ()
    [found] = resolution.objects
    assert (found.type_name, found.look) == ("dict", "{'key': 'value'}")
    assert found.holders == (resolve.Holder(module="m", name="SHARED", file=None, line=None),)
    assert (found.samples, found.threads, found.windows, found.overlap_windows) == (500, 4, 10, 9)
    assert (
        resolve.resolve(snapshot, {id(shared): shared}, looks=False, modules={}).objects[0].look
        is None
    )

    # The samples saw another type at this address: the pinned object can't speak for them.
    snapshot["objects"][0]["type"] = id(list)
    resolution = resolve.resolve(snapshot, {id(shared): shared}, modules={})
    assert resolution.objects == ()
    assert resolution.unnamed[0].type_name == "list"


def sampled(thing: object, **changes: object) -> Any:
    """The part of a snapshot row that `live` reads, for an object."""
    return {"address": id(thing), "type": id(type(thing)), "reused": False, **changes}


def test_live_matches_an_address_to_the_object_living_there() -> None:
    shared = {"key": "value"}
    other = ["a", "list"]
    rows = [sampled(shared), sampled(other, type=id(dict)), sampled(other, reused=True)]
    alive = resolve.census()
    # The dict is where a sample saw a dict. The list is not what the samples saw at
    # its address (a dict, or objects of two types), so it stands for nothing.
    assert resolve.live(rows, alive) == {id(shared): shared}
    # Nothing sampled, nothing found; and the census is never its own answer.
    assert resolve.live([], alive) == {}
    assert resolve.live([sampled(alive)], alive) == {}


def test_live_reaches_what_the_collector_does_not_track() -> None:
    text = "".join(["un", "tracked"])
    number = 10**30
    pair = (number, (text,))
    held = [pair]
    alive = resolve.census()
    found = resolve.live([sampled(text), sampled(pair), sampled(number)], alive)
    assert found == {id(text): text, id(pair): pair, id(number): number}
    del held

    # A constant tuple of tuples: the collector tracks none of it, so the only way in
    # is from the one list that holds it, through each tuple in turn.
    nested = ((7, ("leaf", 2.5)),)
    assert not gc.is_tracked(nested)
    assert not gc.is_tracked(nested[0])
    inner = nested[0][1]
    assert resolve.live([sampled(inner), sampled(inner[1])], [[nested]]) == {
        id(inner): inner,
        id(inner[1]): inner[1],
    }

    # A string only the program's own namespace holds: `__main__` is no longer in
    # `sys.modules` when the program has ended, so its module is handed over.
    name = "".join(["only", "here"])
    program = ModuleType("__main__")
    program.NAME = name  # type: ignore[attr-defined]
    assert resolve.live([sampled(name)], [], {"__main__": program}) == {id(name): name}
    assert resolve.live([sampled(name)], [], {}) == {}


# Runs a reproducer's shared mode under the tap, resolves what it saw, and prints it.
RESOLVED = """
import dataclasses, json, sys
sys.path.insert(0, sys.argv[1])
import _harness
from stinter import _boot, resolve

program = __import__(sys.argv[2])
_boot.start()
_harness.measure(getattr(program, sys.argv[3]), 8, 0.5)
_boot.stop()
_, resolution = resolve.finish()
print(json.dumps(dataclasses.asdict(resolution)))
"""


def resolved(program: str, worker: str) -> dict[str, Any]:
    result = subprocess.run(
        [sys.executable, "-c", RESOLVED, str(BENCH), program, worker],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    resolution: dict[str, Any] = json.loads(result.stdout)
    return resolution


def line_of(file: Path, text: str) -> int:
    lines = file.read_text().splitlines()
    return next(number for number, line in enumerate(lines, 1) if line.strip() == text)


@needs_the_tap
@pytest.mark.skipif(
    sys.version_info < (3, 15),
    reason="CPython issue 159157 is a 3.15 regression: on 3.14 R1 scales and nothing is shared",
)
def test_r1_resolves_to_the_partial_bound_to_shared() -> None:
    source = BENCH / "r1_partial.py"
    resolution = resolved("r1_partial", "call_shared")
    first = resolution["objects"][0]

    assert first["type_name"] == "functools.partial"
    assert first["look"] == "functools.partial(<function f>, 1)"
    assert first["holders"] == [
        {
            "module": "r1_partial",
            "name": "SHARED",
            "file": str(source),
            "line": line_of(source, "SHARED = functools.partial(f, 1)"),
            "kind": "global",
        }
    ]
    # The samples were of its three fields; the partial itself never passes through
    # the shared path.
    assert {field["attribute"]: field["type_name"] for field in first["fields"]} == {
        "func": "function",
        "args": "tuple",
        "keywords": "dict",
    }
    assert first["threads"] == 8
    assert first["samples"] >= 600
    assert first["overlap_windows"] >= 0.5 * first["windows"]

    touched = first["lines"][0]
    assert touched["file"] == str(source)
    assert touched["line"] == line_of(source, "SHARED()")
    assert touched["function"] == "call_shared"
    assert touched["text"] == "SHARED()"
    assert touched["caller"] == "partial_vectorcall"
    assert touched["threads"] == 8
    assert touched["samples"] >= 0.99 * first["samples"]

    # Nothing else in the run is worth a name.
    assert all(other["samples"] < 50 for other in resolution["objects"][1:])
    assert all(other["samples"] < 50 for other in resolution["unnamed"])


@needs_the_tap
def test_r2_resolves_what_both_versions_share() -> None:
    source = BENCH / "r2_modern_di.py"
    resolution = resolved("r2_modern_di", "resolve_shared")
    by_type = {found["type_name"]: found for found in resolution["objects"]}

    # Which objects go through the shared path differs between 3.14 and 3.15; the
    # container's scope and the provider do on both.
    scope = by_type["modern_di.scope.Scope"]
    assert scope["look"] == "<Scope.APP: 1>"
    assert scope["threads"] == 8
    assert scope["samples"] >= 1000
    assert scope["lines"][0]["text"] == "container.scope == scope"
    assert scope["lines"][0]["caller"] is not None

    factory = by_type["modern_di.providers.factory.Factory"]
    touched = factory["lines"][0]
    assert touched["file"] == str(source)
    assert touched["line"] == line_of(source, "CONTAINER.resolve(Service)")
    assert touched["text"] == "CONTAINER.resolve(Service)"
    assert touched["function"] == "resolve_shared"


def test_item_of_names_the_index_or_key_that_holds_an_object() -> None:
    held = object()
    assert resolve.item_of([1, held], held) == "[1]"
    assert resolve.item_of((held,), held) == "[0]"
    assert resolve.item_of({"name": held}, held) == "['name']"
    assert resolve.item_of([1, 2], held) is None
    assert resolve.item_of(Plain(held), held) is None


def test_a_container_a_global_holds_or_a_thread_was_handed_can_be_named() -> None:
    held = 2.5
    bound = (held, 1.5)
    gc.collect()  # the collector stops tracking a tuple of floats
    passed = [held]
    passing = [held]
    module = ModuleType("nearest")
    module.query_point = bound  # type: ignore[attr-defined]
    handed = HandOff("thread", "nearest.py", 9, 9, 0, 9, ((id(passed), id(list), (0,)),))
    allowed = resolve.named_containers({"nearest": module}, [handed])
    assert id(bound) in allowed
    assert id(passed) in allowed
    assert id(passing) not in allowed
    found = resolve.parents(held, containers=allowed)
    assert any(parent is bound for parent in found)
    assert any(parent is passed for parent in found)
    assert not any(parent is passing for parent in found)


CLASSES = """class Config:
    LIMIT = 3
    CACHE = {}

    class Inner:
        CACHE = []


Config.LATER = 1
"""


def test_class_stores_finds_the_line_in_the_class_body() -> None:
    code = compile(CLASSES, "app.py", "exec")
    assert resolve.class_stores(code, "Config", "CACHE") == [3]
    assert resolve.class_stores(code, "Config.Inner", "CACHE") == [6]
    assert resolve.class_stores(code, "Config", "LATER") == []


def test_class_holders_names_the_class_and_its_attribute(tmp_path: Path) -> None:
    source = tmp_path / "app.py"
    source.write_text(CLASSES)
    module = ModuleType("app")
    module.__file__ = str(source)
    exec(compile(CLASSES, str(source), "exec"), vars(module))
    config = vars(module)["Config"]
    (holder,) = resolve.class_holders(config.CACHE, {"app": module})
    assert holder == resolve.Holder("app", "Config.CACHE", str(source), 3, kind="class attribute")
    # A class the module only imported is another module's to name.
    elsewhere = ModuleType("elsewhere")
    elsewhere.Config = config  # type: ignore[attr-defined]
    assert resolve.class_holders(config.CACHE, {"elsewhere": elsewhere}) == []


def test_attribute_holders_go_one_level_under_a_named_object() -> None:
    table: dict[int, int] = {}
    shared = Plain(table)
    named = resolve.Holder("__main__", "SHARED", "/x/app.py", 12)
    (holder,) = resolve.attribute_holders(table, [(shared, (named,)), (Plain(None), ())])
    assert holder == resolve.Holder("__main__", "SHARED.held", "/x/app.py", 12, kind="attribute")
    # Never two levels down.
    deeper = resolve.Holder("__main__", "SHARED.held", None, None, kind="attribute")
    assert resolve.attribute_holders(table, [(shared, (deeper,))]) == []


def test_item_holders_names_the_global_and_the_item(tmp_path: Path) -> None:
    source = tmp_path / "app.py"
    source.write_text("REGISTRY = {}\nPAIR = (1, 2)\n")
    module = ModuleType("app")
    module.__file__ = str(source)
    kept = object()
    module.REGISTRY = {"main": kept}  # type: ignore[attr-defined]
    module.BIG = [None] * resolve.HOLDER_ITEMS + [kept]  # type: ignore[attr-defined]
    (holder,) = resolve.item_holders(kept, {"app": module})
    assert holder == resolve.Holder("app", "REGISTRY['main']", str(source), 1, kind="item")


class Collected:
    pass


def test_role_of_says_what_kind_of_object_changes_the_fix(monkeypatch: pytest.MonkeyPatch) -> None:
    assert resolve.role_of(Plain) == ("class", None)
    assert resolve.role_of(f) == ("function", None)
    assert resolve.role_of(sys) == ("module", None)
    assert resolve.role_of(f.__code__) == ("code", None)
    assert resolve.role_of({}) == (None, None)
    # A type a compiled extension outside the standard library defines.
    extension = ModuleType("fastlib")
    extension.__file__ = "/site-packages/fastlib.cpython-315t-x86_64-linux-gnu.so"
    monkeypatch.setitem(sys.modules, "fastlib", extension)
    monkeypatch.setattr(Collected, "__module__", "fastlib")
    assert resolve.role_of(Collected()) == ("made in C, collected", "fastlib")
    # The standard library's own compiled modules are CPython's, not an extension's.
    import decimal

    assert resolve.role_of(decimal.Decimal(1)) == (None, None)


class Palette(enum.Enum):
    RED = 1


IN_A_CLASS = (resolve.Holder("__main__", "Palette.RED", "/w/app.py", 3, kind="class attribute"),)
AS_A_GLOBAL = (resolve.Holder("__main__", "SHARED", "/w/app.py", 9),)


@pytest.mark.parametrize(
    ("thing", "holders", "version", "role"),
    [
        # Before 3.15 a class's descriptors and values are counted when read through it.
        (staticmethod(f), IN_A_CLASS, (3, 14), "descriptor"),
        (Palette.RED, IN_A_CLASS, (3, 14), "class value"),
        ({}, IN_A_CLASS, (3, 14), "class value"),
        # 3.15 defers both.
        (staticmethod(f), IN_A_CLASS, (3, 15), None),
        (Palette.RED, IN_A_CLASS, (3, 15), None),
        # A partial has a __get__ on 3.14, but a global holds it, not a class.
        (functools.partial(f, 1), AS_A_GLOBAL, (3, 14), None),
        (Palette.RED, (), (3, 14), None),
        # CPython's own functions, made in C, on any version.
        (len, IN_A_CLASS, (3, 14), "built-in function"),
        ("".join, AS_A_GLOBAL, (3, 15), "built-in function"),
    ],
)
def test_a_class_s_descriptors_and_values_have_roles_before_3_15(
    thing: object, holders: tuple[resolve.Holder, ...], version: tuple[int, int], role: str | None
) -> None:
    assert resolve.role_of(thing, holders, version) == (role, None)


LIB = Path("/usr/lib/python3.15t/lib-dynload")


@pytest.mark.parametrize(
    ("file", "collected", "role"),
    [
        ("/site/fastlib.cpython-315t-x86_64-linux-gnu.so", True, "made in C, collected"),
        ("/site/fastlib.cpython-315t-x86_64-linux-gnu.so", False, "made in C"),
        ("/site/fastlib.pyd", False, "made in C"),
        (str(LIB / "_decimal.cpython-315t-x86_64-linux-gnu.so"), False, None),
        ("/site/fastlib/__init__.py", True, None),
        (None, False, None),
    ],
)
def test_made_in(file: str | None, collected: bool, role: str | None) -> None:
    assert resolve.made_in(file, collected=collected, standard=LIB) == role


def test_global_owners_finds_the_global_whose_value_holds_it() -> None:
    table: dict[str, int] = {}
    module = ModuleType("app")
    module.SHARED = Plain(table)  # type: ignore[attr-defined]
    module.SLOTTED = Slotted(table)  # type: ignore[attr-defined]
    module.Plain = Plain  # type: ignore[attr-defined]
    found = resolve.global_owners(table, {"app": module})
    assert sorted(holders[0].name for _, holders in found) == ["SHARED", "SLOTTED"]
    named = resolve.attribute_holders(table, [*found, *found])
    assert sorted(holder.name for holder in named) == ["SHARED.held", "SLOTTED.held"]
