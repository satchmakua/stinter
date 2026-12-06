"""Turn the addresses the tap sampled into things a person recognises (DESIGN.md §4.4).

The tap reports addresses. An address is never followed. It becomes an object in one of
two ways: the tap pinned it (took a reference to it while it was certainly alive), or,
when the program has ended, `live` finds an object still alive whose ``id()`` is that
address and whose type is the one every sample saw there. Any other address stays a
number.

The pure parts (grouping, scanning bytecode for the line that binds a name, turning call
sites into lines) take plain values and are table-tested. `resolve` gathers the facts
from the running interpreter and puts them together.
"""

import dis
import gc
import linecache
import re
import reprlib
import sys
import sysconfig
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from types import (
    BuiltinFunctionType,
    CellType,
    CodeType,
    FrameType,
    FunctionType,
    GetSetDescriptorType,
    MemberDescriptorType,
    ModuleType,
)
from typing import TYPE_CHECKING

from stinter import _boot
from stinter.handoff import ITEMS, Handed, HandOff, handed, handed_ids

if TYPE_CHECKING:
    from stinter._tap import ObjectRow, Snapshot

LOOK_LIMIT = 60
"""The most characters of an object's ``repr`` that are shown."""

TEXT_LIMIT = 40
"""The most characters of a source expression that are shown."""

HOT_SAMPLES = 200
"""Sampled calls an address needs before it is worth naming: the bar the tap's hot list
uses, and the report's sample threshold."""

HOT_THREADS = 2
"""Distinct threads an address needs before it is worth naming."""

MIN_GROUP = 2
"""How many sampled objects an unsampled object must refer to before it is named as the
object the samples are about."""

Site = tuple[int, int | None, int, int, int]
"""One call site as the tap gives it: the code object's address, the instruction's
offset in its bytecode, the C return address, the sampled calls, and the threads."""

_ADDRESS = re.compile(r" at 0x[0-9a-fA-F]+")

# Containers, frames and namespaces refer to nearly everything; they are never named as
# the object a group of samples is about, except a list, tuple or dict that a module
# global holds or that was handed to a thread (`parents`).
_NOT_PARENTS = (dict, list, tuple, set, frozenset, FrameType, ModuleType, CellType, type)

# The containers that can be named for their items.
_CONTAINERS = (list, tuple, dict)

# Types whose objects refer to nothing, so `live` doesn't walk into them.
_LEAVES = frozenset({str, bytes, int, float, complex, bool, type(None)})

# `Py_TPFLAGS_HAVE_GC`: the type's objects take part in garbage collection.
_HAVE_GC = 1 << 14

# Collected types whose objects the collector may still leave untracked.
_SOMETIMES_UNTRACKED = (tuple, frozenset, dict)


GLOBAL = "global"
"""A holder that is a module global."""

CLASS_ATTRIBUTE = "class attribute"
"""A holder that is an attribute of a class a module defines, such as ``Config.CACHE``."""

ATTRIBUTE = "attribute"
"""A holder that is the attribute of another hot object a module global holds, such as
``SHARED.table``."""

ITEM = "item"
"""A holder that is an item of a list, tuple or dict a module global holds, such as
``REGISTRY['main']``."""

HOLDER_ITEMS = 10_000
"""A global's container is searched for an object only when it has at most this many
items; a list of ten million points is passed by."""


@dataclass(frozen=True, slots=True)
class Holder:
    """A name the program reaches an object by: a module global, or one level under one.

    Attributes:
        module: The module's name, such as ``__main__``.
        name: The global's name, or the dotted path from it, such as ``Config.CACHE``.
        file: The module's source file, or None when it has none.
        line: The first line of that file that binds the name, or None when unknown.
            For an `ATTRIBUTE`, the line that binds the global it hangs from.
        kind: `GLOBAL`, `CLASS_ATTRIBUTE`, `ATTRIBUTE` or `ITEM`.
    """

    module: str
    name: str
    file: str | None
    line: int | None
    kind: str = GLOBAL


CLASS = "class"
"""A finding that is a class."""

FUNCTION = "function"
"""A finding that is a function."""

MODULE = "module"
"""A finding that is a module."""

CODE = "code"
"""A finding that is a code object."""

BUILTIN = "built-in function"
"""A finding that is a function or method CPython made in C (`len`, `str.join` bound)."""

DESCRIPTOR = "descriptor"
"""A finding with a ``__get__`` (a staticmethod, classmethod, property or a descriptor of
the program's), on an interpreter that counts references to one a class holds: before
3.15, which gives every function and descriptor in a class body deferred reference
counting when the class is made."""

CLASS_VALUE = "class value"
"""A finding a class attribute holds, on an interpreter that counts a read through the
class: before 3.15, whose specialiser leaves ``Class.NAME`` a plain ``LOAD_ATTR`` when the
value has no deferred reference counting."""

DEFERS_CLASS_ATTRIBUTES = (3, 15)
"""The first version that stops counting reads of a class's functions, descriptors and
values from Python code."""

MADE_IN_C = "made in C"
"""A finding whose type a compiled extension module defines, not tracked by the garbage
collector."""

MADE_IN_C_COLLECTED = "made in C, collected"
"""A finding whose type a compiled extension module defines, tracked by the garbage
collector."""

_COMPILED = (".so", ".pyd")

DEFINED = "defined"
"""A creation line that is a function's, class's or code object's own definition."""

TRACED = "traced"
"""A creation line `tracemalloc` gave in a second run (``--origins``)."""


@dataclass(frozen=True, slots=True)
class Created:
    """Where an object was created.

    Attributes:
        file: The source file.
        line: The line.
        how: `DEFINED` or `TRACED`.
    """

    file: str
    line: int
    how: str


@dataclass(frozen=True, slots=True)
class Line:
    """A source line whose bytecode dropped references to an object.

    Attributes:
        file: The source file.
        line: The line number.
        function: The qualified name of the function the line is in.
        text: The expression on that line that was running, or None when it can't be
            shown (no source, or it spans lines).
        caller: The C function that dropped the reference, or None when unnamed.
        samples: Sampled calls from this line.
        threads: How many threads were sampled here, at least.
    """

    file: str
    line: int
    function: str
    text: str | None
    caller: str | None
    samples: int
    threads: int


@dataclass(frozen=True, slots=True)
class Field:
    """A sampled object that the named object refers to.

    Attributes:
        attribute: The attribute of the named object that holds it, or its item for a
            container, such as ``[1]``, or None when it is reached some other way.
        type_name: Its type, such as ``tuple``.
        look: A short ``repr``, or None when looks are off.
        samples: Sampled calls on it.
    """

    attribute: str | None
    type_name: str
    look: str | None
    samples: int


@dataclass(frozen=True, slots=True)
class Resolved:
    """One object the samples are about, named.

    Attributes:
        address: The object's address.
        type_name: Its type, such as ``functools.partial``.
        look: A short ``repr``, or None when looks are off.
        holders: The names it is reached by: the module globals that are it, else the
            class attributes, else the attribute of another hot object, else an item of
            a global's container (`Holder`).
        fields: The sampled objects it refers to, by attribute name. Not empty when
            the samples were of its fields and not of the object itself.
        lines: The source lines that dropped the references, most sampled first.
        samples: Sampled calls: on the object, or on its fields together.
        threads: Distinct threads sampled on it.
        windows: The windows it was sampled in.
        overlap_windows: Of those, the windows with two or more threads on it.
        cycles: The sum of the sampled calls' time stamp ticks.
        median_cycles: The median ticks of one sampled call.
        handed: The calls that handed it to threads (DESIGN.md §6.3).
        created: Where it was created, when that is known: a definition line, or the
            line ``--origins`` found.
        role: What kind of object it is, where that changes the fix: `CLASS`,
            `FUNCTION`, `MODULE`, `CODE`, `MADE_IN_C` or `MADE_IN_C_COLLECTED`; None for
            anything else.
        extension: For an object made in C, the extension module that defines its type.
    """

    address: int
    type_name: str
    look: str | None
    holders: tuple[Holder, ...]
    fields: tuple[Field, ...]
    lines: tuple[Line, ...]
    samples: int
    threads: int
    windows: int
    overlap_windows: int
    cycles: int
    median_cycles: int
    handed: tuple[Handed, ...] = ()
    created: Created | None = None
    role: str | None = None
    extension: str | None = None


@dataclass(frozen=True, slots=True)
class Unnamed:
    """An address that was sampled but has no object to speak for it, so it has no name.

    Attributes:
        address: The address that was sampled. A number only: nothing is left there.
        type_name: The type its samples saw, or None when that type is gone too or the
            address stood for objects of several types.
        lines: The source lines that dropped the references.
        samples: Sampled calls on the address.
        threads: Distinct threads sampled on it.
        windows: The windows it was sampled in.
        overlap_windows: Of those, the windows with two or more threads on it.
        cycles: The sum of the sampled calls' time stamp ticks.
        median_cycles: The median ticks of one sampled call.
    """

    address: int
    type_name: str | None
    lines: tuple[Line, ...]
    samples: int
    threads: int
    windows: int
    overlap_windows: int
    cycles: int
    median_cycles: int


@dataclass(frozen=True, slots=True)
class Resolution:
    """What a snapshot's addresses turned out to be.

    Attributes:
        objects: The named objects, most sampled first.
        unnamed: The addresses with no object to name, most sampled first.
    """

    objects: tuple[Resolved, ...]
    unnamed: tuple[Unnamed, ...]


def type_name(kind: type) -> str:
    """Name a type the way a person would write it.

    Args:
        kind: The type.

    Returns:
        ``module.QualName``, or the bare name for a builtin.
    """
    module = kind.__module__
    if not isinstance(module, str) or module == "builtins":
        return kind.__qualname__
    return f"{module}.{kind.__qualname__}"


def look(thing: object) -> str:
    """Give a short ``repr`` of an object: enough to recognise it, never all of it.

    Args:
        thing: The object.

    Returns:
        At most `LOOK_LIMIT` characters, with memory addresses left out.
    """
    shortener = reprlib.Repr()
    shortener.maxother = shortener.maxstring = shortener.maxlong = 2 * LOOK_LIMIT
    try:
        text = shortener.repr(thing)
    except Exception:  # a broken __repr__ in the profiled program is its own business
        return f"<{type_name(type(thing))}>"
    text = _ADDRESS.sub("", text)
    return text if len(text) <= LOOK_LIMIT else text[: LOOK_LIMIT - 3] + "..."


def stores(code: CodeType, name: str) -> list[int]:
    """Find the lines of a module's code that bind a global name.

    Args:
        code: The module's compiled code.
        name: The global's name.

    Returns:
        The line numbers, without repeats: the module's own statements first, in
        order, then ``global`` assignments inside its functions.
    """
    lines: list[int] = []

    def visit(code: CodeType, *, module_level: bool) -> None:
        for instruction in dis.get_instructions(code):
            binds = instruction.opname == "STORE_GLOBAL" or (
                module_level and instruction.opname == "STORE_NAME"
            )
            position = instruction.positions
            line = position.lineno if position is not None else None
            if binds and instruction.argval == name and line and line not in lines:
                lines.append(line)
        for constant in code.co_consts:
            if isinstance(constant, CodeType):
                visit(constant, module_level=False)

    visit(code, module_level=True)
    return lines


def role_of(
    thing: object,
    holders: Sequence[Holder] = (),
    version: tuple[int, int] = (sys.version_info.major, sys.version_info.minor),
) -> tuple[str | None, str | None]:
    """Say what kind of object a finding is, where that changes what fixes it.

    Args:
        thing: The object.
        holders: The names that hold it.
        version: The interpreter's major and minor version.

    Returns:
        Its role, and for an object made in C the extension module that defines its
        type: a module loaded from a compiled file outside the standard library.
    """
    if isinstance(thing, type):
        return CLASS, None
    if isinstance(thing, FunctionType):
        return FUNCTION, None
    if isinstance(thing, ModuleType):
        return MODULE, None
    if isinstance(thing, CodeType):
        return CODE, None
    if isinstance(thing, BuiltinFunctionType):
        return BUILTIN, None
    kind = type(thing)
    if version < DEFERS_CLASS_ATTRIBUTES and any(
        holder.kind == CLASS_ATTRIBUTE for holder in holders
    ):
        return (DESCRIPTOR if hasattr(kind, "__get__") else CLASS_VALUE), None
    file = getattr(sys.modules.get(kind.__module__), "__file__", None)
    role = made_in(
        file if isinstance(file, str) else None,
        collected=bool(kind.__flags__ & _HAVE_GC),
        standard=Path(sysconfig.get_path("platstdlib")).resolve(),
    )
    return role, kind.__module__ if role else None


def made_in(file: str | None, *, collected: bool, standard: Path) -> str | None:
    """Decide whether a type's module makes its objects in C, outside CPython.

    Args:
        file: The file the type's module was loaded from, or None.
        collected: Whether the garbage collector tracks the type's objects.
        standard: The folder of the standard library's compiled modules.

    Returns:
        `MADE_IN_C_COLLECTED` or `MADE_IN_C` for a compiled module outside the standard
        library, else None.
    """
    if file is None or not file.endswith(_COMPILED):
        return None
    if Path(file).resolve().is_relative_to(standard):
        return None
    return MADE_IN_C_COLLECTED if collected else MADE_IN_C


def defined_at(thing: object) -> Created | None:
    """Give a function, class or code object's own definition line.

    Args:
        thing: The object.

    Returns:
        Where it is defined, or None for any other object or one with no source file.
    """
    code = getattr(thing, "__code__", None) if isinstance(thing, FunctionType) else thing
    if isinstance(code, CodeType):
        return Created(code.co_filename, code.co_firstlineno, DEFINED)
    if isinstance(thing, type):
        line = vars(thing).get("__firstlineno__")
        module = sys.modules.get(thing.__module__)
        file = getattr(module, "__file__", None)
        if isinstance(line, int) and isinstance(file, str):
            return Created(file, line, DEFINED)
    return None


def class_stores(code: CodeType, qualname: str, name: str) -> list[int]:
    """Find the lines of a class body that bind one of its attributes.

    Args:
        code: The compiled module the class is defined in.
        qualname: The class's qualified name, such as ``Config``.
        name: The attribute's name.

    Returns:
        The line numbers, without repeats, in order.
    """
    lines: list[int] = []
    waiting = [code]
    while waiting:
        current = waiting.pop()
        if current.co_qualname == qualname and current is not code:
            for instruction in dis.get_instructions(current):
                position = instruction.positions
                line = position.lineno if position is not None else None
                if (
                    instruction.opname == "STORE_NAME"
                    and instruction.argval == name
                    and line
                    and line not in lines
                ):
                    lines.append(line)
        waiting.extend(constant for constant in current.co_consts if isinstance(constant, CodeType))
    return lines


def module_code(module: ModuleType) -> CodeType | None:
    """Compile a module's source again, to look at its bytecode.

    Args:
        module: The module.

    Returns:
        Its code, or None when it has no Python source file that compiles.
    """
    file = getattr(module, "__file__", None)
    if not isinstance(file, str) or not file.endswith(".py"):
        return None
    try:
        return compile(Path(file).read_bytes(), file, "exec", dont_inherit=True)
    except OSError, SyntaxError, ValueError:
        return None


def global_holders(thing: object, modules: Mapping[str, ModuleType]) -> list[Holder]:
    """Find the module globals that are an object.

    Args:
        thing: The object.
        modules: The modules to look through, by name: ``sys.modules``.

    Returns:
        One holder per global that is `thing`, the program's own module
        (``__main__``) first, each with the line that binds it where that can be found.
    """
    holders = []
    for module_name, module in sorted(
        modules.items(), key=lambda item: (item[0] != "__main__", item[0])
    ):
        names = getattr(module, "__dict__", None)
        if not isinstance(names, dict):
            continue
        found = [name for name, value in list(names.items()) if value is thing]
        if not found:
            continue
        code = module_code(module)
        file = getattr(module, "__file__", None)
        for name in found:
            lines = stores(code, name) if code is not None else []
            holders.append(
                Holder(
                    module=module_name,
                    name=name,
                    file=file if isinstance(file, str) else None,
                    line=lines[0] if lines else None,
                )
            )
    return holders


def class_holders(thing: object, modules: Mapping[str, ModuleType]) -> list[Holder]:
    """Find the class attributes that are an object, in the classes modules define.

    Only classes a module binds to one of its globals, and defines itself, are looked
    at; only their own attributes, not those they inherit.

    Args:
        thing: The object.
        modules: The modules to look through, by name.

    Returns:
        One holder per class attribute that is `thing`, the program's own module first,
        each with the line of the class body that binds it where that can be found.
    """
    holders = []
    for module_name, module in sorted(
        modules.items(), key=lambda item: (item[0] != "__main__", item[0])
    ):
        names = getattr(module, "__dict__", None)
        if not isinstance(names, dict):
            continue
        classes = [
            value
            for value in list(names.values())
            if isinstance(value, type) and getattr(value, "__module__", None) == module_name
        ]
        found = [
            (kind, attribute)
            for kind in classes
            for attribute, value in list(vars(kind).items())
            if value is thing
        ]
        if not found:
            continue
        code = module_code(module)
        file = getattr(module, "__file__", None)
        for kind, attribute in found:
            lines = class_stores(code, kind.__qualname__, attribute) if code is not None else []
            holders.append(
                Holder(
                    module=module_name,
                    name=f"{kind.__qualname__}.{attribute}",
                    file=file if isinstance(file, str) else None,
                    line=lines[0] if lines else None,
                    kind=CLASS_ATTRIBUTE,
                )
            )
    return holders


def attribute_holders(
    thing: object, others: Iterable[tuple[object, Sequence[Holder]]]
) -> list[Holder]:
    """Find the attributes of named objects that are an object, one level down.

    Args:
        thing: The object.
        others: Objects that a global or a class attribute holds (other hot objects,
            and `global_owners`), each with its holders.

    Returns:
        One holder per such object whose attribute is `thing`: named by the path from
        that holder, such as ``SHARED.table``, with the line that binds it. An object
        listed twice gives one holder.
    """
    holders: list[Holder] = []
    seen: set[int] = set()
    for owner, held in others:
        if owner is thing or not held or held[0].kind in (ATTRIBUTE, ITEM) or id(owner) in seen:
            continue
        seen.add(id(owner))
        attribute = attribute_of(owner, thing)
        if attribute is None:
            continue
        first = held[0]
        holders.append(
            Holder(
                module=first.module,
                name=f"{first.name}.{attribute}",
                file=first.file,
                line=first.line,
                kind=ATTRIBUTE,
            )
        )
    return holders


def global_owners(
    thing: object, modules: Mapping[str, ModuleType]
) -> list[tuple[object, Sequence[Holder]]]:
    """Find the module globals whose value refers to an object, to name it through them.

    The object's referrers come from the garbage collector; an instance that keeps its
    attributes in a ``__dict__`` is reached through that dict. Modules, classes and
    functions are passed by: a class's attributes are `class_holders`' to name.

    Args:
        thing: The object.
        modules: The modules whose globals count.

    Returns:
        Each global's value that refers to `thing`, with the global as its holder.
    """
    referrers = gc.get_referrers(thing)
    candidates = [each for each in referrers if not isinstance(each, _NOT_PARENTS)]
    for each in referrers:
        if type(each) is dict:
            candidates.extend(
                owner
                for owner in gc.get_referrers(each)
                if getattr(owner, "__dict__", None) is each and not isinstance(owner, type)
            )
    found: list[tuple[object, Sequence[Holder]]] = []
    for owner in candidates:
        if isinstance(owner, ModuleType | type | FunctionType):
            continue
        holders = global_holders(owner, modules)
        if holders:
            found.append((owner, holders))
    return found


def item_holders(thing: object, modules: Mapping[str, ModuleType]) -> list[Holder]:
    """Find the items of module globals' lists, tuples and dicts that are an object.

    Args:
        thing: The object.
        modules: The modules to look through, by name.

    Returns:
        One holder per item that is `thing`, such as ``REGISTRY['main']``, the program's
        own module first, each with the line that binds the global. Containers of more
        than `HOLDER_ITEMS` items are passed by.
    """
    holders = []
    for module_name, module in sorted(
        modules.items(), key=lambda item: (item[0] != "__main__", item[0])
    ):
        names = getattr(module, "__dict__", None)
        if not isinstance(names, dict):
            continue
        found = [
            (name, place)
            for name, value in list(names.items())
            if type(value) in _CONTAINERS
            and _holds(value, thing, HOLDER_ITEMS)
            and (place := item_of(value, thing)) is not None
        ]
        if not found:
            continue
        code = module_code(module)
        file = getattr(module, "__file__", None)
        for name, place in found:
            lines = stores(code, name) if code is not None else []
            holders.append(
                Holder(
                    module=module_name,
                    name=f"{name}{place}",
                    file=file if isinstance(file, str) else None,
                    line=lines[0] if lines else None,
                    kind=ITEM,
                )
            )
    return holders


def attribute_of(owner: object, thing: object) -> str | None:
    """Find which attribute of an object holds another.

    Looks in the owner's own attributes, then in the slots its type defines in C or
    with ``__slots__``. Runs none of the program's Python code.

    Args:
        owner: The object that refers to `thing`.
        thing: The object referred to.

    Returns:
        The attribute's name, or None when `thing` isn't held as a plain attribute.
    """
    try:
        own = vars(owner)
    except TypeError:
        own = {}
    for name, value in list(own.items()):
        if value is thing:
            return name
    kind = type(owner)
    for name in dir(kind):
        descriptor = next((vars(base)[name] for base in kind.__mro__ if name in vars(base)), None)
        if not isinstance(descriptor, (MemberDescriptorType, GetSetDescriptorType)):
            continue
        try:
            value = descriptor.__get__(owner, kind)
        except Exception:  # an unset slot, or a getter that refuses
            continue
        if value is thing:
            return name
    return None


def item_of(owner: object, thing: object) -> str | None:
    """Find which item of a list, tuple or dict another object is.

    Args:
        owner: The container.
        thing: The object it holds.

    Returns:
        Such as ``[1]`` or ``['name']``, or None when `owner` isn't a list, tuple or
        dict, or doesn't hold `thing`.
    """
    if isinstance(owner, list | tuple) and type(owner) in (list, tuple):
        for index, item in enumerate(list(owner)):
            if item is thing:
                return f"[{index}]"
    elif isinstance(owner, dict) and type(owner) is dict:
        for key, value in list(owner.items()):
            if value is thing:
                return f"[{key!r}]"
    return None


def named_containers(
    modules: Mapping[str, ModuleType], handoffs: Iterable[HandOff]
) -> dict[int, object | None]:
    """List the containers that may be named for their items.

    A list, tuple or dict usually refers to things in passing; one bound to a module
    global, or handed to a thread whole, is one the program shares on purpose.

    Args:
        modules: The modules whose globals count.
        handoffs: What the program handed to its threads.

    Returns:
        By ``id()``, each list, tuple or dict a module global holds, and each object
        handed to a thread as a whole argument; a global's container with the
        container itself, a handed one with None, since only its id was kept.
    """
    found: dict[int, object | None] = dict.fromkeys(handed_ids(handoffs))
    for module in modules.values():
        names = getattr(module, "__dict__", None)
        if isinstance(names, dict):
            found.update(
                (id(value), value) for value in list(names.values()) if type(value) in _CONTAINERS
            )
    return found


def _holds(container: object, thing: object, limit: int = ITEMS) -> bool:
    """Say whether a small list, tuple or dict holds an object as one of its items.

    Args:
        container: The container.
        thing: The object.
        limit: The most items a container may have to be looked into.

    Returns:
        True when `thing` is among its items (a dict's values), looked at only when it
        has no more than `limit` of them.
    """
    if not isinstance(container, list | tuple | dict) or len(container) > limit:
        return False
    values = list(container.values()) if isinstance(container, dict) else list(container)
    return any(value is thing for value in values)


def parents(
    thing: object, ignore: Iterable[int] = (), containers: Mapping[int, object | None] = {}
) -> list[object]:
    """Find the objects that refer to an object and could be named in its place.

    Args:
        thing: The object.
        ignore: The ``id()`` of objects to leave out.
        containers: The lists, tuples and dicts that may be named anyway, by ``id()``:
            `named_containers`. Those given as objects are looked into directly, since
            the garbage collector stops tracking a tuple of numbers and can't find it.

    Returns:
        The objects that refer to `thing`, without containers (other than those in
        `containers`), frames, modules, classes and cells.
    """
    skip = set(ignore)
    found = [
        referrer
        for referrer in gc.get_referrers(thing)
        if id(referrer) not in skip
        and (
            not isinstance(referrer, _NOT_PARENTS)
            or (type(referrer) in _CONTAINERS and id(referrer) in containers)
        )
    ]
    seen = {id(each) for each in found} | skip
    found.extend(
        container
        for address, container in containers.items()
        if container is not None and address not in seen and _holds(container, thing)
    )
    return found


def group(
    referrers: Mapping[int, Sequence[int]],
    lines: Mapping[int, frozenset[tuple[str, int]]],
) -> dict[int, list[int]]:
    """Decide which sampled objects are listed under an object that refers to them.

    A partial's function, arguments and keywords are one finding, not three
    (DESIGN.md §4.3). An object adopts the sampled objects it refers to when they are
    dropped at a line in common and either the object was sampled itself, or it
    refers to `MIN_GROUP` or more of them. The second case is the one CPython issue
    159157 needs: the shared partial never passes through the sampled path, only its
    three fields do.

    Args:
        referrers: For each sampled object's address, the ids of the objects that
            refer to it and could be named in its place.
        lines: For each sampled object's address, the (file, line) pairs that
            dropped references to it.

    Returns:
        The adopted addresses by the id of the object that adopts them, each list in
        the order given. A sampled object is adopted by at most one object: the one
        that would adopt the most, the first given on a tie. An object that is itself
        adopted adopts nothing.
    """
    candidates: dict[int, list[int]] = {}
    for child, owners in referrers.items():
        for owner in owners:
            if owner != child and child not in candidates.setdefault(owner, []):
                candidates[owner].append(child)

    def related(owner: int, children: list[int]) -> list[int]:
        if owner in lines:
            # The owner was sampled too: it adopts what is dropped where it is.
            return [child for child in children if lines[child] & lines[owner]]
        common = [
            child
            for child in children
            if any(lines[child] & lines[other] for other in children if other != child)
        ]
        return common if len(common) >= MIN_GROUP else []

    groups: dict[int, list[int]] = {}
    adopted: set[int] = set()
    ranked = sorted(candidates.items(), key=lambda item: -len(related(*item)))
    for owner, children in ranked:
        if owner in adopted:
            continue
        mine = [child for child in related(owner, children) if child not in adopted]
        mine = [child for child in mine if child not in groups]
        if not mine or (owner not in lines and len(mine) < MIN_GROUP):
            continue
        groups[owner] = mine
        adopted.update(mine)
    return groups


def source_text(file: str, line: int, start: int | None, end: int | None) -> str | None:
    """Cut the expression at the given columns out of a source line.

    Args:
        file: The source file.
        line: The line number.
        start: The column the expression starts at, as a UTF-8 byte offset.
        end: The column it ends at.

    Returns:
        The expression, at most `TEXT_LIMIT` characters, or None when the line or the
        columns aren't available.
    """
    if start is None or end is None:
        return None
    source = linecache.getline(file, line)
    text = source.encode()[start:end].decode(errors="replace").strip()
    if not text:
        return None
    return text if len(text) <= TEXT_LIMIT else text[: TEXT_LIMIT - 3] + "..."


def touched(
    sites: Iterable[Site],
    codes: Mapping[int, CodeType],
    name_function: Callable[[int], str | None],
) -> tuple[Line, ...]:
    """Turn call sites into the source lines that dropped the references.

    Args:
        sites: The call sites of one object, or of several taken together.
        codes: Live code objects by ``id()``.
        name_function: Names the C function a return address is in.

    Returns:
        One entry per source line, most sampled first. Sites whose code object is no
        longer alive, or whose instruction is unknown, are left out. A line's thread
        count is the largest of its sites', so it is a lower bound.
    """
    samples: dict[tuple[str, int, str, str | None], int] = {}
    threads: dict[tuple[str, int, str, str | None], int] = {}
    callers: dict[tuple[str, int, str, str | None], dict[int, int]] = {}
    for code_address, offset, caller, count, site_threads in sites:
        code = codes.get(code_address)
        if code is None or offset is None:
            continue
        positions = list(code.co_positions())
        index = offset // 2
        if not 0 <= index < len(positions):
            continue
        line, end_line, start, end = positions[index]
        if line is None:
            continue
        text = source_text(code.co_filename, line, start, end) if line == end_line else None
        key = (code.co_filename, line, code.co_qualname, text)
        samples[key] = samples.get(key, 0) + count
        threads[key] = max(threads.get(key, 0), site_threads)
        by_caller = callers.setdefault(key, {})
        by_caller[caller] = by_caller.get(caller, 0) + count
    found = []
    for key, count in samples.items():
        file, line, function, text = key
        most = max(callers[key].items(), key=lambda item: item[1])[0]
        found.append(
            Line(
                file=file,
                line=line,
                function=function,
                text=text,
                caller=name_function(most),
                samples=count,
                threads=threads[key],
            )
        )
    found.sort(key=lambda entry: (-entry.samples, entry.file, entry.line))
    return tuple(found)


def live_code() -> dict[int, CodeType]:
    """Collect every code object alive in the interpreter.

    Returns:
        The code objects by ``id()``. In the free-threaded build the garbage collector
        tracks them all.
    """
    return {id(thing): thing for thing in gc.get_objects() if type(thing) is CodeType}


def live_types() -> dict[int, type]:
    """Collect every type alive in the interpreter.

    Returns:
        The types by ``id()``, found by walking down from ``object``.
    """
    found: dict[int, type] = {}
    waiting: list[type] = [object]
    while waiting:
        kind = waiting.pop()
        if id(kind) in found:
            continue
        found[id(kind)] = kind
        try:
            waiting.extend(type.__subclasses__(kind))
        except TypeError:
            continue
    return found


def census() -> list[object]:
    """List every object the garbage collector tracks, right now.

    Take it as soon as the program has ended, before anything else is built: an object
    made afterwards can land on the address of one that died, and `live` would then
    take it for the object that was sampled there.

    Returns:
        The tracked objects. The list holds a reference to each.
    """
    return gc.get_objects()


def live(
    rows: Iterable[ObjectRow],
    alive: Sequence[object],
    modules: Mapping[str, ModuleType] | None = None,
) -> dict[int, object]:
    """Find the sampled objects that are still alive, without following an address.

    Every object in `alive` is compared by ``id()`` with the sampled addresses. What the
    garbage collector doesn't track (strings, numbers, tuples of them) is reached from
    what refers to it; that walk visits the whole heap, so it is made only when an
    address is still unmatched whose type the collector may leave untracked. A match
    counts only when the object's type is the one every sample saw at that address.

    The object found is the one that was living at the address when the program ended.
    If an earlier object of the same type lived there and died during the run, its
    samples are counted with this one's: only a pin rules that out (DESIGN.md §4.4).

    Args:
        rows: The snapshot's objects.
        alive: The objects alive when the program ended: `census`.
        modules: Modules whose namespaces are searched too, for the program's own
            ``__main__``, which is no longer in ``sys.modules``.

    Returns:
        The objects found, by address.
    """
    wanted = {row["address"]: row["type"] for row in rows if not row["reused"]}
    found: dict[int, object] = {}
    if not wanted:
        return found

    def take(thing: object) -> bool:
        address = id(thing)
        if wanted.get(address) != id(type(thing)) or address in found or thing is alive:
            return False
        found[address] = thing
        return True

    for thing in alive:
        take(thing)
    kinds = live_types()
    if not any(
        kind is not None
        and (not kind.__flags__ & _HAVE_GC or issubclass(kind, _SOMETIMES_UNTRACKED))
        for kind in (kinds.get(wanted[address]) for address in wanted.keys() - found.keys())
    ):
        return found
    waiting: list[object] = [vars(module) for module in (modules or {}).values()]
    waiting.extend(alive)
    # Untracked containers (a tuple of numbers, a tuple of those) are walked too, once
    # each; they can't form a cycle, or the collector would be tracking them.
    walked: set[int] = set()
    while waiting and len(found) < len(wanted):
        for child in gc.get_referents(waiting.pop()):
            take(child)
            if type(child) not in _LEAVES and not gc.is_tracked(child) and id(child) not in walked:
                walked.add(id(child))
                waiting.append(child)
    return found


def _line_keys(found: Iterable[Line]) -> frozenset[tuple[str, int]]:
    """The (file, line) pairs of some lines.

    Args:
        found: The lines.

    Returns:
        Their files and line numbers.
    """
    return frozenset((entry.file, entry.line) for entry in found)


def resolve(
    snapshot: Snapshot,
    named: Mapping[int, object],
    *,
    looks: bool = True,
    name_function: Callable[[int], str | None] = _boot.function_at,
    modules: Mapping[str, ModuleType] | None = None,
    handoffs: Sequence[HandOff] = (),
) -> Resolution:
    """Name what a snapshot's addresses were.

    Call it with sampling stopped. Only the objects in `named` are ever treated as
    objects; every other address in the snapshot stays a number.

    Args:
        snapshot: What the tap saw.
        named: The objects that stand for their addresses: the ones the tap pinned
            (`_boot.take_pinned`) and the ones found alive at the end (`live`).
        looks: Whether to include a short ``repr`` of each object.
        name_function: Names the C function a return address is in.
        modules: The modules to search for holders; ``sys.modules`` when None.
        handoffs: What the program handed to its threads.

    Returns:
        The named objects and the addresses left unnamed.
    """
    modules = dict(sys.modules) if modules is None else modules
    codes = live_code()
    types = live_types()
    rows: dict[int, ObjectRow] = {}
    unnamed = []
    for row in snapshot["objects"]:
        thing = named.get(row["address"])
        # An object whose address also stood for something else earlier in the run
        # can't answer for all of the address's samples.
        if thing is not None and not row["reused"] and id(type(thing)) == row["type"]:
            rows[row["address"]] = row
            continue
        kind = None if row["reused"] else types.get(row["type"])
        unnamed.append(
            Unnamed(
                address=row["address"],
                type_name=type_name(kind) if kind is not None else None,
                lines=touched(row["sites"], codes, name_function),
                samples=row["samples"],
                threads=row["threads"],
                windows=row["windows"],
                overlap_windows=row["overlap_windows"],
                cycles=row["cycles"],
                median_cycles=row["median_cycles"],
            )
        )

    lines = {address: touched(row["sites"], codes, name_function) for address, row in rows.items()}
    owners: dict[int, object] = {address: named[address] for address in rows}
    referrers: dict[int, list[int]] = {}
    containers = named_containers(modules, handoffs)
    for address in rows:
        found = parents(named[address], containers=containers)
        referrers[address] = [id(owner) for owner in found]
        owners.update((id(owner), owner) for owner in found)
    groups = group(referrers, {address: _line_keys(found) for address, found in lines.items()})
    adopted = {child for children in groups.values() for child in children}

    def describe(thing: object) -> str | None:
        return look(thing) if looks else None

    objects = []
    for address in [*rows, *(owner for owner in groups if owner not in rows)]:
        if address in adopted:
            continue
        thing = owners[address]
        children = groups.get(address, [])
        members = [rows[child] for child in children]
        own = [rows[address]] if address in rows else []
        counted = [*own, *members]
        lead = max(counted, key=lambda row: row["samples"])
        holders = tuple(global_holders(thing, modules) or class_holders(thing, modules))
        role, extension = role_of(thing, holders)
        objects.append(
            Resolved(
                address=address,
                type_name=type_name(type(thing)),
                look=describe(thing),
                holders=holders,
                fields=tuple(
                    sorted(
                        (
                            Field(
                                attribute=attribute_of(thing, named[child])
                                or item_of(thing, named[child]),
                                type_name=type_name(type(named[child])),
                                look=describe(named[child]),
                                samples=rows[child]["samples"],
                            )
                            for child in children
                        ),
                        key=lambda field: (field.attribute is None, field.attribute or ""),
                    )
                ),
                lines=touched(
                    (site for row in counted for site in row["sites"]), codes, name_function
                ),
                samples=sum(row["samples"] for row in counted),
                threads=max(row["threads"] for row in counted),
                windows=lead["windows"],
                overlap_windows=lead["overlap_windows"],
                cycles=sum(row["cycles"] for row in counted),
                median_cycles=lead["median_cycles"],
                handed=handed(thing, handoffs),
                created=defined_at(thing),
                role=role,
                extension=extension,
            )
        )
    # One level down: an object nothing names may be the attribute of one that is named,
    # or an item of a global's container.
    named_ones = [(owners[entry.address], entry.holders) for entry in objects if entry.holders]
    objects = [
        entry
        if entry.holders
        else replace(
            entry,
            holders=tuple(
                attribute_holders(
                    owners[entry.address],
                    [*named_ones, *global_owners(owners[entry.address], modules)],
                )
                or item_holders(owners[entry.address], modules)
            ),
        )
        for entry in objects
    ]
    objects.sort(key=lambda entry: (-entry.samples, entry.address))
    unnamed.sort(key=lambda entry: (-entry.samples, entry.address))
    return Resolution(objects=tuple(objects), unnamed=tuple(unnamed))


def finish(
    main: ModuleType | None = None, *, looks: bool = True, handoffs: Sequence[HandOff] = ()
) -> tuple[Snapshot, Resolution]:
    """Name what the tap saw, once the program has ended and the tap has stopped.

    The order matters: the census of live objects comes first, before the pinned
    objects and the snapshot are built (see `census`). Only addresses sampled often
    enough, from enough threads, are matched to live objects: the ones a report could
    show.

    Args:
        main: The program's own ``__main__`` module, when it ran inside this
            interpreter; it is searched like the modules in ``sys.modules``.
        looks: Whether to include a short ``repr`` of each object.
        handoffs: What the program handed to its threads.

    Returns:
        The tap's snapshot, and what its addresses turned out to be.
    """
    alive = census()
    pinned = _boot.take_pinned()
    snapshot = _boot.snapshot()
    modules = dict(sys.modules)
    if main is not None:
        modules["__main__"] = main
    hot = (
        row
        for row in snapshot["objects"]
        if row["samples"] >= HOT_SAMPLES and row["threads"] >= HOT_THREADS
    )
    named = {**live(hot, alive, modules), **pinned}
    del alive
    return snapshot, resolve(snapshot, named, looks=looks, modules=modules, handoffs=handoffs)
