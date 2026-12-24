"""Load the tap into the interpreter that runs the profiled program.

This is the only module that imports the tap (DESIGN.md §5): everything else asks
through here, so the native code has one door. It looks symbols up for `doctor`, and
starts and stops the sampler. Running a whole program under the sampler is built on
top of this.
"""

import ast
import builtins
import importlib.util
import io
import os
import shlex
import shutil
import sys
import threading
import traceback
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from types import CodeType, ModuleType
from typing import TYPE_CHECKING, Literal

from stinter import _tap

if TYPE_CHECKING:
    from stinter._tap import Examination, Snapshot

HOOK_TARGET = "_Py_DecRefShared"
"""The interpreter function the sampler hooks: the shared reference-count decrement."""

IMMORTALIZER = "_Py_SetImmortal"
"""The interpreter function the immortal experiment calls (DESIGN.md §6.5)."""

ENTRY_BYTES = 20
"""How many of a function's first bytes to show: enough for the instructions a patch displaces."""

DEFAULT_RATE = 64
"""Sample 1 call in this many unless told otherwise (DESIGN.md §4.2)."""


class TapRefused(Exception):
    """The tap wouldn't start. The message says why; the program can still run, unprofiled."""


class CommandRefused(Exception):
    """The command given to `stinter run` can't be run inside this interpreter."""


@dataclass(frozen=True, slots=True)
class Program:
    """A program to run inside this interpreter, the way the interpreter itself would.

    Attributes:
        kind: ``script`` for a file, ``module`` for ``-m``, ``code`` for ``-c``.
        target: The script's path, the module's name, or the code.
        arguments: The program's own arguments.
    """

    kind: Literal["script", "module", "code"]
    target: str
    arguments: tuple[str, ...]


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


UNSUPPORTED_PROCESSOR = (
    "The tap can't patch this processor's machine code; x86-64 and aarch64 only."
)
"""What a build of the tap for any other processor says when asked to patch."""


def sentence(reason: str) -> str:
    """Make a sentence of a reason the tap gave.

    Args:
        reason: The tap's words, which start in lower case and end without a stop.

    Returns:
        The same words with a capital and a full stop.
    """
    return reason[:1].upper() + reason[1:] + "."


def examine() -> Examination:
    """Have the tap check everything `start` checks and work the patch out, unwritten.

    Nothing in the process is changed: the page the patch would jump to is built and
    unmapped again, and the interpreter's function is never touched.

    Returns:
        What the tap found.

    Raises:
        TapRefused: The tap can't look: it was built for a processor it can't patch,
            or it has already been started in this process.
    """
    look = getattr(_tap, "examine", None)
    if look is None:
        raise TapRefused(UNSUPPORTED_PROCESSOR)
    try:
        found: Examination = look()
    except RuntimeError as reason:
        raise TapRefused(sentence(str(reason))) from None
    return found


PIN_HARMLESS = "harmless"
"""Pin only the objects a pin can't change the behaviour of. The default."""

PIN_ANY = "any"
"""Pin every object sampled often enough, which can change how the program runs."""

PIN_NEVER = "never"
"""Take no reference to any object."""


MAX_RATE = 1_000_000
"""The sparsest sampling the tap takes: 1 call in this many."""


def rate_refusal(rate: int) -> str | None:
    """Say why the tap wouldn't take a sampling rate.

    Checked here and not only in the tap, which reads the rate as a 32-bit number and
    can't be handed a negative one to refuse.

    Args:
        rate: Sample 1 call in this many.

    Returns:
        The reason, or None when the rate is one the tap takes.
    """
    if 1 <= rate <= MAX_RATE:
        return None
    return f"The sampling rate must be between 1 and {MAX_RATE}, not {rate}."


def start(rate: int = DEFAULT_RATE, *, pin: str = PIN_HARMLESS) -> None:
    """Start sampling the interpreter's shared reference-count decrements.

    Call it before the program starts any thread: the tap patches the interpreter only
    while the process has one.

    Args:
        rate: Sample 1 call in this many, on average.
        pin: Which of the objects sampled most to keep alive until `take_pinned`:
            `PIN_HARMLESS`, `PIN_ANY` or `PIN_NEVER` (DESIGN.md §4.4).

    Raises:
        TapRefused: The tap can't start here. Nothing in the process was changed
            (DESIGN.md §6.7).
    """
    begin = getattr(_tap, "start", None)
    if begin is None:
        raise TapRefused(UNSUPPORTED_PROCESSOR)
    refused = rate_refusal(rate)
    if refused is not None:
        raise TapRefused(refused)
    try:
        begin(rate, pin)
    except RuntimeError as reason:
        raise TapRefused(sentence(str(reason))) from None


def stop() -> bool:
    """Stop sampling and collect what is still buffered.

    Returns:
        True if the sampler was running.
    """
    end = getattr(_tap, "stop", None)
    return end() if end is not None else False


def take_pinned() -> dict[int, object]:
    """Return the objects the sampler pinned since the last call, keyed by address.

    Returns:
        The pinned objects. The sampler has held a reference to each since it was
        sampled, so each is the object its address stood for from then on
        (DESIGN.md §4.4).
    """
    take = getattr(_tap, "take_pinned", None)
    return take() if take is not None else {}


def function_at(address: int) -> str | None:
    """Name the C function whose machine code holds an address.

    Args:
        address: A return address from a snapshot's call sites.

    Returns:
        The function's name, or None when the symbol tables don't cover the address.
    """
    return _tap.function_at(address)


def snapshot(limit: int = 256) -> Snapshot:
    """Return what the sampler has seen so far.

    Args:
        limit: The most objects to return, most sampled first.

    Returns:
        The totals and the per-object rows. Addresses are numbers; nothing here turns
        one back into an object (DESIGN.md §4.4).
    """
    return _tap.snapshot(limit)


def immortalize(thing: object) -> None:
    """Make an object immortal: its reference count never changes again, and it is never freed.

    For the immortal experiment only (DESIGN.md §6.5). Call it while no other thread
    can reach the object: the interpreter rewrites the object's count in place.

    Args:
        thing: The object.

    Raises:
        TapRefused: The interpreter doesn't export the function that does it. The
            object is left as it was.
    """
    try:
        _tap.immortalize(thing)
    except RuntimeError as reason:
        message = str(reason)
        raise TapRefused(message[:1].upper() + message[1:] + ".") from None


def before_first_thread(action: Callable[[], None]) -> None:
    """Have something done once, just before the program starts its first thread.

    By then the program's module globals exist and no worker has touched them. Only
    `threading.Thread.start` is wrapped: a thread pool starts its workers through it
    too. The wrapper takes itself off again the first time it runs, so later thread
    starts cost nothing extra.

    Args:
        action: What to do. It runs on the thread that starts the first thread.
    """
    original = threading.Thread.start
    waiting = threading.Lock()

    def start(thread: threading.Thread) -> None:
        with waiting:
            if vars(threading.Thread)["start"] is start:
                type.__setattr__(threading.Thread, "start", original)
                action()
        original(thread)

    type.__setattr__(threading.Thread, "start", start)


def starts_this_interpreter(
    name: str | None,
    executable: str,
    *,
    find: Callable[[str], str | None] = shutil.which,
    real: Callable[[str], str] = os.path.realpath,
) -> bool:
    """Say whether a command word runs the interpreter that is running now.

    Args:
        name: The first word of a command, or None.
        executable: This interpreter: ``sys.executable``.
        find: Finds a program on ``PATH``, as `shutil.which` does.
        real: Resolves symbolic links, as `os.path.realpath` does.

    Returns:
        True when `name` is found and is the same file as `executable`.
    """
    found = find(name) if name else None
    return found is not None and real(found) == real(executable)


def shebang_interpreter(path: str) -> str | None:
    """Read which interpreter a script's first line asks for.

    Args:
        path: The script.

    Returns:
        The interpreter named after ``#!``, looking past ``/usr/bin/env`` and its
        options, or None when the file has no such line or can't be read.
    """
    try:
        with open(path, "rb") as script:
            first = script.readline(512)
    except OSError:
        return None
    if not first.startswith(b"#!"):
        return None
    try:
        words = shlex.split(first[2:].decode())
    except UnicodeDecodeError, ValueError:
        return None
    if words and os.path.basename(words[0]) == "env":
        words = [word for word in words[1:] if not word.startswith("-") and "=" not in word]
    return words[0] if words else None


def plan(
    command: Sequence[str],
    executable: str,
    *,
    find: Callable[[str], str | None] = shutil.which,
    real: Callable[[str], str] = os.path.realpath,
    shebang: Callable[[str], str | None] = shebang_interpreter,
) -> Program:
    """Work out what a command line would have this interpreter run.

    `stinter run` profiles the program inside the interpreter that runs Stinter, so
    the command has to be one that starts this interpreter: ``python program.py``,
    ``python -m module``, ``python -c code``, a script whose first line names this
    interpreter, or a ``.py`` file (DESIGN.md §6.1).

    Args:
        command: The command line after ``--``.
        executable: This interpreter: ``sys.executable``.
        find: Finds a program on ``PATH``, as `shutil.which` does.
        real: Resolves symbolic links, as `os.path.realpath` does.
        shebang: Reads the interpreter a script's first line names.

    Returns:
        The program to run.

    Raises:
        CommandRefused: The command starts something else, or asks for interpreter
            options, which can't be applied to an interpreter that is already running.
    """

    def is_this_interpreter(name: str | None) -> bool:
        return starts_this_interpreter(name, executable, find=find, real=real)

    if not command:
        raise CommandRefused(
            "Give the command to run after --, such as: python -m stinter run -- python program.py"
        )
    first, rest = command[0], list(command[1:])
    if is_this_interpreter(first):
        if not rest:
            raise CommandRefused(
                f"{first} alone would start a prompt. Give it a script, -m module or -c code."
            )
        if rest[0] in ("-m", "-c"):
            if len(rest) < 2:
                raise CommandRefused(f"{rest[0]} needs something to run after it.")
            kind: Literal["module", "code"] = "module" if rest[0] == "-m" else "code"
            return Program(kind, rest[1], tuple(rest[2:]))
        if rest[0].startswith("-"):
            raise CommandRefused(
                f"The interpreter is already running, so its option {rest[0]} can't be applied "
                "now. Give interpreter options to the interpreter that runs Stinter, before "
                "-m stinter."
            )
        return Program("script", rest[0], tuple(rest[1:]))
    path = find(first)
    if path is not None and is_this_interpreter(shebang(path)):
        return Program("script", path, tuple(rest))
    if first.endswith(".py"):
        return Program("script", first, tuple(rest))
    what = "isn't a program I can find" if path is None else "starts something else"
    raise CommandRefused(
        f"Stinter profiles a program inside the interpreter that runs Stinter ({executable}), "
        f"and {first} {what}. Start the command with that interpreter: python -m stinter run -- "
        "python program.py"
    )


def _exit_status(stop: SystemExit) -> int:
    """Turn a ``SystemExit`` into a process exit status, the way the interpreter does.

    Args:
        stop: The exception the program raised to exit.

    Returns:
        0 for no code, the code when it is an integer, and 1 after printing anything
        else to standard error.
    """
    if stop.code is None:
        return 0
    if isinstance(stop.code, int):
        return stop.code
    print(stop.code, file=sys.stderr)
    return 1


def _compile(source: str | bytes, filename: str) -> CodeType:
    """Compile a program the way the interpreter compiles one it was given to run.

    Through a syntax tree, not from the text: on a free-threaded build ``compile()``
    keeps a code object's constants mortal when it is handed text, which the
    interpreter's own compile of a script doesn't. Mortal, every thread that loads a
    constant writes its count, and on 3.14 that alone made CPython's ``mult_constant``
    benchmark six times slower at 16 threads instead of seven times faster. From a
    tree, the constants are made immortal as they are for ``python script.py``. A
    program that doesn't parse raises `SyntaxError`, as it would for the interpreter.

    Args:
        source: The program's text, as bytes when read from a file so that its
            encoding declaration applies.
        filename: The name tracebacks give it.

    Returns:
        The program's code.
    """
    tree = ast.parse(source, filename, "exec")
    return compile(tree, filename, "exec", dont_inherit=True)


def _prepare(program: Program, main: ModuleType) -> CodeType | None:
    """Compile a program and set up ``__main__``, ``sys.argv`` and ``sys.path`` for it.

    Args:
        program: What to run.
        main: The module the program will run in.

    Returns:
        The program's code, or None when the module to run doesn't exist; that is
        said on standard error.
    """
    if program.kind == "script":
        path = program.target
        with io.open_code(path) as source:
            code = _compile(source.read(), path)
        main.__file__ = path
        directory = os.path.dirname(os.path.realpath(path))
        # `python -m stinter` put the working directory first; a script run directly
        # has its own directory there instead.
        if sys.path and sys.path[0] in ("", os.getcwd()):
            sys.path[0] = directory
        else:
            sys.path.insert(0, directory)
        sys.argv = [path, *program.arguments]
        return code
    if program.kind == "code":
        sys.argv = ["-c", *program.arguments]
        return _compile(program.target, "<string>")
    spec = importlib.util.find_spec(program.target)
    if spec is not None and spec.submodule_search_locations is not None:
        spec = importlib.util.find_spec(f"{program.target}.__main__")
    get_code = getattr(spec.loader, "get_code", None) if spec is not None else None
    found = get_code(spec.name) if spec is not None and get_code is not None else None
    if spec is None or not isinstance(found, CodeType):
        print(f"No module named {program.target} that can be run.", file=sys.stderr)
        return None
    main.__spec__ = spec
    main.__package__ = spec.parent
    main.__dict__["__loader__"] = spec.loader
    if spec.origin is not None:
        main.__file__ = spec.origin
    sys.argv = [spec.origin or program.target, *program.arguments]
    return found


def execute(program: Program) -> tuple[int, ModuleType]:
    """Run a program in this interpreter as its ``__main__`` and wait for its threads.

    The program gets its own ``__main__`` module, its own ``sys.argv`` and the
    ``sys.path[0]`` the interpreter would have given it. The module stays in
    ``sys.modules`` afterwards, so the program's globals are still alive, and still
    findable by name, when the report is written.

    Args:
        program: What to run.

    Returns:
        The exit status the program would have ended with (1 after an uncaught
        exception, whose traceback is printed; 130 after Ctrl+C), and the program's
        ``__main__`` module.
    """
    main = ModuleType("__main__")
    # The module, as the interpreter gives a program's ``__main__``; an imported module,
    # this one included, sees the module's dict instead.
    main.__dict__["__builtins__"] = builtins
    try:
        code = _prepare(program, main)
    except OSError, SyntaxError, ValueError, ImportError:
        traceback.print_exc()
        return 1, main
    if code is None:
        return 1, main

    sys.modules["__main__"] = main
    status = 0
    try:
        exec(code, main.__dict__)
        # The interpreter waits for a program's threads before it exits; so does this.
        for thread in threading.enumerate():
            if thread is not threading.current_thread() and not thread.daemon:
                thread.join()
    except SystemExit as stop:
        status = _exit_status(stop)
    except KeyboardInterrupt:
        status = 130
    except BaseException:  # whatever the program raised: say so, and still report
        traceback.print_exc()
        status = 1
    sys.stdout.flush()
    sys.stderr.flush()
    return status, main
