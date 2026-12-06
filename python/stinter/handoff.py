"""Record what a program hands to its threads, and the line that hands it (DESIGN.md §6.3).

An object passed to every thread in ``threading.Thread(args=...)`` or
``executor.submit(...)`` is shared, but no module global holds it, so a report can't say
where it comes from by its holder. While the program runs, `record` wraps the two calls
that hand objects to threads and notes, for each call, its place in the source and the
``id()`` and type of every argument, and of the items of small lists, tuples and dicts
among them. Only numbers are kept: no reference to anything the program made, so nothing
lives longer than it would have. It costs a little at each thread start, which is rare,
and nothing on the path the threads then run.

What an argument was called is worked out at report time, from the call's source (the
pure parts below), and only for the hand-offs a finding needs.
"""

import ast
import concurrent.futures.thread
import functools
import linecache
import sys
import threading
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from types import FrameType
from typing import Any

ITEMS = 64
"""Containers with at most this many items have their items recorded too. A larger one
is recorded as itself only: listing ten million points at a thread start would cost
more than the thread."""

TEXT_LIMIT = 72
"""The most characters of a hand-off call's source that are shown."""

THREAD = "thread"
"""A hand-off through ``threading.Thread(...)``."""

SUBMIT = "submit"
"""A hand-off through ``ThreadPoolExecutor.submit(...)``, which ``map`` calls too."""

type Where = tuple[int | str, ...]
"""Which argument an object was: its position or keyword, then, for an item of a
container argument, the item's index or key."""

# Frames in these files are the plumbing between the program's call and the wrapper.
_PLUMBING = frozenset(
    str(Path(module.__file__).resolve())
    for module in (threading, concurrent.futures.thread, sys.modules[__name__])
    if module.__file__
)
_FUTURES = str(Path(concurrent.futures.thread.__file__ or "").resolve().parent)


@dataclass(frozen=True, slots=True)
class HandOff:
    """One call that handed objects to a thread.

    Attributes:
        kind: `THREAD` or `SUBMIT`.
        file: The source file of the call.
        line: The line the call starts on.
        end_line: The line it ends on, or None when unknown.
        start: The column it starts at, as a UTF-8 byte offset, or None when unknown.
        end: The column it ends at on `end_line`, or None when unknown.
        objects: For each object handed over, its ``id()``, the ``id()`` of its type,
            and where it was among the arguments.
    """

    kind: str
    file: str
    line: int
    end_line: int | None
    start: int | None
    end: int | None
    objects: tuple[tuple[int, int, Where], ...]


@dataclass(frozen=True, slots=True)
class Handed:
    """How a named object reached its threads, as the report says it.

    Attributes:
        file: The source file of the call that handed it over.
        line: The line of that call.
        argument: What the object was called there, such as ``query_point`` or
            ``query_point[1]``, or None when the source doesn't say.
        text: The call as written, shortened, or None when there is no source.
    """

    file: str
    line: int
    argument: str | None
    text: str | None


def entries(arguments: Iterable[tuple[int | str, object]]) -> list[tuple[int, int, Where]]:
    """List the objects among a call's arguments, one level into small containers.

    Args:
        arguments: Each argument with its position or keyword.

    Returns:
        ``(id, id of type, where)`` for each argument, then for each item of a list,
        tuple or dict argument of at most `ITEMS` items (a dict's values, by key).
    """
    found: list[tuple[int, int, Where]] = []
    for name, value in arguments:
        found.append((id(value), id(type(value)), (name,)))
        if isinstance(value, list | tuple) and type(value) in (list, tuple) and len(value) <= ITEMS:
            found.extend(
                (id(item), id(type(item)), (name, index)) for index, item in enumerate(value)
            )
        elif isinstance(value, dict) and type(value) is dict and len(value) <= ITEMS:
            found.extend(
                (id(item), id(type(item)), (name, repr(key)))
                for key, item in list(value.items())
                if type(key) in (str, int)
            )
    return found


def plumbing(file: str) -> bool:
    """Say whether a source file is part of the standard library's thread plumbing.

    Args:
        file: A code object's file name.

    Returns:
        True for `threading`, `concurrent.futures` and this module, by the path as
        written or as resolved.
    """
    names = [file]
    if file and not file.startswith("<"):
        names.append(str(Path(file).resolve()))
    return any(name in _PLUMBING or name.startswith(_FUTURES) for name in names)


def caller(frame: FrameType | None) -> FrameType | None:
    """Find the program's frame that made a hand-off, past the standard library's plumbing.

    ``executor.map`` calls ``submit`` itself, and a ``Thread`` subclass calls
    ``Thread.__init__`` through ``super()``; the line that matters is the program's.

    Args:
        frame: The frame to start from: the wrapper's caller.

    Returns:
        The first frame outside `threading` and `concurrent.futures`, or None.
    """
    while frame is not None and plumbing(frame.f_code.co_filename):
        frame = frame.f_back
    return frame


def place(frame: FrameType) -> tuple[int, int | None, int | None, int | None]:
    """Find where in its source a frame's current call is.

    Args:
        frame: The frame, stopped at a call.

    Returns:
        The call's first line, last line, first column and last column. Only the first
        line is certain; the rest is None when the code doesn't record positions.
    """
    positions = list(frame.f_code.co_positions())
    index = frame.f_lasti // 2
    if 0 <= index < len(positions):
        line, end_line, start, end = positions[index]
        if line is not None:
            return line, end_line, start, end
    return frame.f_lineno or 0, None, None, None


class Recorder:
    """Wraps the calls that hand objects to threads, and keeps what they handed.

    A new one isn't recording yet. One at a time: `start` puts the wrappers in, `stop`
    takes them out and returns what was recorded.
    """

    def __init__(self) -> None:  # noqa: D107 - the class says what a new one is
        self._lock = threading.Lock()
        self._handoffs: list[HandOff] = []
        self._originals: list[tuple[type, str, object]] = []

    def note(self, kind: str, arguments: Iterable[tuple[int | str, object]]) -> None:
        """Record one hand-off, made by the program's frame that called the wrapper.

        Args:
            kind: `THREAD` or `SUBMIT`.
            arguments: The objects handed over, each with its position or keyword.
        """
        frame = caller(sys._getframe(2))
        if frame is None:
            return
        line, end_line, start, end = place(frame)
        handoff = HandOff(
            kind=kind,
            file=frame.f_code.co_filename,
            line=line,
            end_line=end_line,
            start=start,
            end=end,
            objects=tuple(entries(arguments)),
        )
        del frame
        with self._lock:
            self._handoffs.append(handoff)

    def start(self) -> None:
        """Wrap ``threading.Thread.__init__`` and ``ThreadPoolExecutor.submit``."""
        thread_init = threading.Thread.__init__
        submit = concurrent.futures.thread.ThreadPoolExecutor.submit
        recorder = self

        @functools.wraps(thread_init)
        def init(thread: threading.Thread, *args: Any, **kwargs: Any) -> None:
            thread_init(thread, *args, **kwargs)
            # A pool's own workers are started from inside `submit`, with the pool's
            # plumbing as their arguments; the submit call is the hand-off.
            file = sys._getframe(1).f_code.co_filename
            if plumbing(file) and not file.endswith("threading.py"):
                return
            given = getattr(thread, "_args", ())
            named = getattr(thread, "_kwargs", {})
            recorder.note(
                THREAD,
                [
                    *enumerate(given if isinstance(given, tuple) else ()),
                    *(named.items() if isinstance(named, dict) else ()),
                ],
            )

        def submitted(
            executor: Any, fn: Callable[..., object], /, *args: Any, **kwargs: Any
        ) -> Any:
            recorder.note(SUBMIT, [*enumerate(args), *kwargs.items()])
            return submit(executor, fn, *args, **kwargs)

        self._originals = [
            (threading.Thread, "__init__", thread_init),
            (concurrent.futures.thread.ThreadPoolExecutor, "submit", submit),
        ]
        type.__setattr__(threading.Thread, "__init__", init)
        type.__setattr__(concurrent.futures.thread.ThreadPoolExecutor, "submit", submitted)

    def stop(self) -> tuple[HandOff, ...]:
        """Take the wrappers out.

        Returns:
            Every hand-off recorded, in the order they were made.
        """
        for owner, name, original in self._originals:
            type.__setattr__(owner, name, original)
        self._originals = []
        with self._lock:
            return tuple(self._handoffs)


def call_text(file: str, handoff: HandOff) -> str | None:
    """Cut a hand-off's call out of its source, on one line.

    Args:
        file: The source file.
        handoff: The hand-off.

    Returns:
        The call with its runs of white space made single spaces, at most `TEXT_LIMIT`
        characters, or None when the source or the columns aren't there.
    """
    if handoff.start is None or handoff.end is None or handoff.end_line is None:
        return None
    lines = [
        linecache.getline(file, number).encode()
        for number in range(handoff.line, handoff.end_line + 1)
    ]
    if not all(lines):
        return None
    if len(lines) == 1:
        cut = lines[0][handoff.start : handoff.end]
    else:
        cut = b"".join([lines[0][handoff.start :], *lines[1:-1], lines[-1][: handoff.end]])
    text = " ".join(cut.decode(errors="replace").split())
    if not text:
        return None
    return text if len(text) <= TEXT_LIMIT else text[: TEXT_LIMIT - 3] + "..."


def _call_at(tree: ast.AST, line: int, start: int | None) -> ast.Call | None:
    """Find the call that starts at a place in a parsed module.

    Args:
        tree: The parsed module.
        line: The line the call starts on.
        start: Its first column as a UTF-8 byte offset, or None to take the first call
            on the line.

    Returns:
        The call, or None.
    """
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and node.lineno == line
            and (start is None or node.col_offset == start)
        ):
            return node
    return None


def _argument(call: ast.Call, kind: str, which: int | str) -> ast.expr | None:
    """Find the expression a hand-off's argument was written as.

    Args:
        call: The call.
        kind: `THREAD` or `SUBMIT`.
        which: The argument's position among those handed over, or its keyword.

    Returns:
        The expression, or None when the call doesn't spell it out (``*args``, a
        tuple built elsewhere).
    """
    if kind == SUBMIT:
        # ``map`` hands over items of its iterables, not the arguments written.
        if getattr(call.func, "attr", getattr(call.func, "id", None)) != "submit":
            return None
        if isinstance(which, str):
            return next((word.value for word in call.keywords if word.arg == which), None)
        positional = call.args[1:]
        if any(isinstance(argument, ast.Starred) for argument in positional):
            return None
        return positional[which] if which < len(positional) else None
    words = {word.arg: word.value for word in call.keywords}
    if isinstance(which, str):
        given = words.get("kwargs")
        if isinstance(given, ast.Dict):
            for key, value in zip(given.keys, given.values, strict=True):
                if isinstance(key, ast.Constant) and key.value == which:
                    return value
        if isinstance(given, ast.Call) and getattr(given.func, "id", None) == "dict":
            return next((word.value for word in given.keywords if word.arg == which), None)
        return None
    # Thread(group, target, name, args, kwargs): args is the fourth positional.
    given = words.get("args", call.args[3] if len(call.args) > 3 else None)
    if isinstance(given, ast.Tuple | ast.List) and not any(
        isinstance(item, ast.Starred) for item in given.elts
    ):
        return given.elts[which] if which < len(given.elts) else None
    return None


def argument_text(source: str, handoff: HandOff, where: Where) -> str | None:
    """Name an object handed over by the expression it was written as.

    Args:
        source: The source of the file the hand-off is in.
        handoff: The hand-off.
        where: Where the object was among its arguments.

    Returns:
        Such as ``query_point``, or ``query_point[1]`` for an item, or None when the
        source doesn't say.
    """
    try:
        tree = ast.parse(source)
    except SyntaxError, ValueError:
        return None
    call = _call_at(tree, handoff.line, handoff.start)
    if call is None:
        return None
    expression = _argument(call, handoff.kind, where[0])
    if expression is None:
        return None
    text = ast.unparse(expression)
    if len(where) > 1:
        index = where[1]
        text += f"[{index}]"
    return text


def handed(
    thing: object,
    handoffs: Iterable[HandOff],
    source: Callable[[str], str | None] | None = None,
) -> tuple[Handed, ...]:
    """Say how an object reached its threads.

    An object matches a recorded one when both its ``id()`` and its type's are the
    ones recorded. Like a match at the end of the run (DESIGN.md §4.4), that can't tell
    the object from one of the same type that held the address earlier and died.

    Args:
        thing: An object Stinter holds a reference to.
        handoffs: What was recorded.
        source: Reads a file's source; None reads it from disk through `linecache`.

    Returns:
        One entry per call that handed it over, in the order the calls were made;
        a call that handed it over twice is listed once.
    """
    read = source or _read
    address, kind = id(thing), id(type(thing))
    found: list[Handed] = []
    seen: set[tuple[str, int]] = set()
    for handoff in handoffs:
        for object_id, type_id, where in handoff.objects:
            if object_id != address or type_id != kind or (handoff.file, handoff.line) in seen:
                continue
            seen.add((handoff.file, handoff.line))
            text = read(handoff.file)
            found.append(
                Handed(
                    file=handoff.file,
                    line=handoff.line,
                    argument=argument_text(text, handoff, where) if text else None,
                    text=call_text(handoff.file, handoff),
                )
            )
            break
    return tuple(found)


def _read(file: str) -> str | None:
    """Read a source file through `linecache`.

    Args:
        file: The file.

    Returns:
        Its source, or None when there is none.
    """
    lines = linecache.getlines(file)
    return "".join(lines) if lines else None


def handed_ids(handoffs: Iterable[HandOff]) -> frozenset[int]:
    """List the ``id()`` of every object handed to a thread as a whole argument.

    Args:
        handoffs: What was recorded.

    Returns:
        The ids. Items of containers are left out: they were not handed over alone.
    """
    return frozenset(
        object_id
        for handoff in handoffs
        for object_id, _, where in handoff.objects
        if len(where) == 1
    )
