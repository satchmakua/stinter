"""Find the line each finding was created at, in a second run with tracing on (DESIGN.md §4.4).

`tracemalloc` takes a lock on every allocation while it traces, which would change the
contention being measured, so it never runs in the measured run. ``stinter run --origins``
runs the program a second time, through this module's loader, with tracing on from the
interpreter's start and one frame kept per allocation. When the program ends, each of the
first run's findings is found again by the name that holds it and checked by its type, and
`tracemalloc` says where it was allocated. The second run is not measured.

An object no name holds (one handed to threads only, or one the program dropped) can't be
found again in another process, so it gets no creation line.
"""

import argparse
import json
import signal
import subprocess
import sys
import tempfile
import tracemalloc
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType

from stinter import _boot
from stinter.resolve import Resolved, type_name
from stinter.try_ import TryError, Unreachable, locate, parse_target

LOADER = ("-X", "tracemalloc=1", "-m", "stinter.origins")
"""How the second run is started: this module, with tracing on from the start."""


@dataclass(frozen=True, slots=True)
class Wanted:
    """A finding of the first run, to be found again in the second.

    Attributes:
        key: The finding's address in the first run, in hexadecimal: how the answer
            is matched back to it.
        type_name: Its type, as `resolve.type_name` writes it.
        target: The name that holds it, as ``MODULE:PATH``, such as
            ``app:REGISTRY['main']``.
    """

    key: str
    type_name: str
    target: str


def wanted(objects: Iterable[Resolved]) -> list[Wanted]:
    """List the objects a second run can find again: those a name holds.

    Args:
        objects: The first run's findings.

    Returns:
        One entry per object with a holder whose name `try` could read, in order.
    """
    found = []
    for each in objects:
        if not each.holders:
            continue
        holder = each.holders[0]
        target = f"{holder.module}:{holder.name}"
        try:
            parse_target(target)
        except TryError:
            continue
        found.append(Wanted(key=hex(each.address), type_name=each.type_name, target=target))
    return found


def allocated(
    wants: Iterable[Wanted], modules: Mapping[str, ModuleType]
) -> dict[str, list[object]]:
    """Find each wanted object and the line `tracemalloc` says allocated it.

    Args:
        wants: What to find.
        modules: The loaded modules, with the program's own as ``__main__``.

    Returns:
        By key, ``[file, line]``, for each object found with the type it had in the
        first run and a traceback from `tracemalloc`.
    """
    found: dict[str, list[object]] = {}
    for want in wants:
        try:
            thing = locate(parse_target(want.target), modules)
        except TryError, Unreachable:
            continue
        if type_name(type(thing)) != want.type_name:
            continue
        traceback = tracemalloc.get_object_traceback(thing)
        if traceback is None or not len(traceback):
            continue
        frame = traceback[-1]
        found[want.key] = [frame.filename, frame.lineno]
    return found


def inside(argv: Sequence[str]) -> int:
    """Run a program with tracing on, and write where the wanted objects were created.

    This is what ``python -X tracemalloc=1 -m stinter.origins`` runs.

    Args:
        argv: ``--want FILE --out FILE -- command``. The wanted file is a JSON list of
            `Wanted` fields; the answer is a JSON object from `allocated`.

    Returns:
        The program's exit status; 2 when the command can't be run inside this
        interpreter.
    """
    parser = argparse.ArgumentParser(
        prog="python -m stinter.origins",
        description="Run a program with tracemalloc on for `stinter run --origins`.",
    )
    parser.add_argument("--want", required=True, metavar="FILE")
    parser.add_argument("--out", required=True, metavar="FILE")
    parser.add_argument("program", nargs=argparse.REMAINDER, metavar="command")
    arguments = parser.parse_args(argv)
    command = list(arguments.program)
    if command and command[0] == "--":
        command = command[1:]
    try:
        program = _boot.plan(command, sys.executable)
    except _boot.CommandRefused as refused:
        print(refused, file=sys.stderr)
        return 2
    wants = [Wanted(**each) for each in json.loads(Path(arguments.want).read_text())]
    status, main = _boot.execute(program)
    found = allocated(wants, {**sys.modules, "__main__": main})
    Path(arguments.out).write_text(json.dumps(found))
    return status


def second_run(
    command: Sequence[str], wants: Sequence[Wanted]
) -> tuple[dict[str, tuple[str, int]], str | None]:
    """Run the program again with tracing on, and read where its findings were created.

    Args:
        command: The program's command line, as the first run was given it.
        wants: The findings to look for.

    Returns:
        By key, the file and line each object was allocated at; and why the run
        didn't give an answer, or None when it did.
    """
    with tempfile.TemporaryDirectory(prefix="stinter-origins-") as folder:
        want_file = Path(folder) / "want.json"
        out_file = Path(folder) / "out.json"
        want_file.write_text(json.dumps([vars_of(want) for want in wants]))
        result = subprocess.run(
            [
                sys.executable,
                *LOADER,
                "--want",
                str(want_file),
                "--out",
                str(out_file),
                "--",
                *command,
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
        )
        if not out_file.exists():
            return {}, f"the second run ended before the program did ({ended(result)})"
        answer = json.loads(out_file.read_text())
    return {key: (str(file), int(line)) for key, (file, line) in answer.items()}, None


def ended(result: subprocess.CompletedProcess[str]) -> str:
    """Say how a second run that wrote no answer ended.

    Args:
        result: The finished second run.

    Returns:
        The signal that stopped it, with the likeliest reason for SIGKILL; otherwise
        the last line it wrote to standard error, or its exit status.
    """
    if result.returncode < 0:
        try:
            name = signal.Signals(-result.returncode).name
        except ValueError:
            name = f"signal {-result.returncode}"
        if name == "SIGKILL":
            return (
                "stopped by SIGKILL, most likely out of memory: tracemalloc keeps a record "
                "of every live allocation"
            )
        return f"stopped by {name}"
    last = result.stderr.strip().splitlines()[-1:]
    return last[0] if last else f"status {result.returncode}"


def vars_of(want: Wanted) -> dict[str, str]:
    """Write a wanted object as the loader reads it.

    Args:
        want: The wanted object.

    Returns:
        Its fields by name.
    """
    return {"key": want.key, "type_name": want.type_name, "target": want.target}


if __name__ == "__main__":
    sys.exit(inside(sys.argv[1:]))
