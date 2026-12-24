"""``stinter run``: run a program under the sampler and report what it found.

The program runs inside this interpreter, as its ``__main__``, with the tap started
before any of its code. When it ends, sampling stops, the sampled objects that are still
alive are named, and the report is printed, and saved as JSON when ``--out`` names a
file (DESIGN.md §6.1, §6.2). If the tap can't start, the reason is printed and the
program runs unprofiled (DESIGN.md §6.7).
"""

import argparse
import os
import platform
import shlex
import sys
import time
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

from stinter import (
    __version__,
    _boot,
    doctor,
    document,
    findings,
    handoff,
    origins,
    report,
    resolve,
)
from stinter.interpreter import GIL_REFUSAL, current, refusal
from stinter.resolve import TRACED, Created


def add_arguments(parser: argparse.ArgumentParser) -> None:
    """Add `run`'s options and its command to a parser.

    Args:
        parser: The `run` command's parser.
    """
    parser.add_argument(
        "--rate",
        type=int,
        default=_boot.DEFAULT_RATE,
        metavar="N",
        help="sample 1 shared decrement in N (default: %(default)s)",
    )
    parser.add_argument(
        "--min-share",
        type=float,
        default=findings.MIN_SHARE,
        metavar="SHARE",
        help="report an object only when dropping references to it took at least this "
        "share of the threads' CPU time (default: %(default)s)",
    )
    pinning = parser.add_mutually_exclusive_group()
    pinning.add_argument(
        "--pin",
        action="store_const",
        dest="pin",
        const=_boot.PIN_ANY,
        default=_boot.PIN_HARMLESS,
        help="keep every hot object alive so that one the program drops before it ends "
        "can still be named; this can change how the program runs",
    )
    pinning.add_argument(
        "--no-pin",
        action="store_const",
        dest="pin",
        const=_boot.PIN_NEVER,
        help="take no reference to any object, not even where it is harmless; objects "
        "still alive when the program ends are named all the same",
    )
    parser.add_argument(
        "--no-repr",
        action="store_true",
        help="leave the short repr of each object out of the report",
    )
    parser.add_argument(
        "--out",
        metavar="FILE",
        help="also save the report as JSON, for `stinter report FILE` to print again",
    )
    parser.add_argument(
        "--origins",
        action="store_true",
        help="run the program a second time with tracemalloc on, to say where each "
        "finding was created; the second run is not measured",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="check everything and work the patch out, then stop: nothing is patched "
        "and the program isn't started",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        dest="everything",
        help="also list the objects that were shared but uncontended, and the ones that "
        "were gone before they could be named",
    )
    parser.add_argument(
        "program",
        nargs=argparse.REMAINDER,
        metavar="command",
        help="the program to run, after --: python program.py, python -m module",
    )


def run(arguments: argparse.Namespace) -> int:
    """Run a program under the sampler and print the report.

    Args:
        arguments: The parsed command line: `rate`, `min_share`, `pin`, `no_repr`,
            `out`, `origins`, `dry_run`, `everything`, `program`.

    Returns:
        The program's own exit status; 2 when the command can't be run inside this
        interpreter, or `out` is in a folder that isn't there; 1 on an interpreter
        running with the GIL, or when the program ended well and the report couldn't
        be saved.
    """
    command = list(arguments.program)
    if command and command[0] == "--":
        command = command[1:]
    interpreter = current()
    reason = refusal(interpreter)
    if reason == GIL_REFUSAL:
        print(reason, file=sys.stderr)
        return 1
    try:
        program = _boot.plan(command, sys.executable)
    except _boot.CommandRefused as refused:
        print(refused, file=sys.stderr)
        return 2
    # Where the report goes is settled now: the program may change the working folder, and
    # a folder that isn't there is better said before the program has run for an hour.
    out = None if arguments.out is None else Path(arguments.out).resolve()
    if out is not None and not out.parent.is_dir():
        print(
            f"Can't save the report as {arguments.out}: that folder isn't there.",
            file=sys.stderr,
        )
        return 2

    if arguments.dry_run:
        diagnosis = doctor.gather()
        print("\n".join(diagnosis.lines))
        rate_problem = _boot.rate_refusal(arguments.rate)
        if rate_problem is not None:
            print(f"This command wouldn't be profiled. {rate_problem}")
        print(f"Dry run: nothing was patched, and {shlex.join(command)} was not started.")
        return 0 if diagnosis.ready and rate_problem is None else 1

    profiling = False
    if reason is None:
        try:
            _boot.start(arguments.rate, pin=arguments.pin)
            profiling = True
        except _boot.TapRefused as refused:
            reason = str(refused)
    if not profiling:
        print(
            f"Not profiling. {reason} The program runs as it would without Stinter.",
            file=sys.stderr,
        )

    started = datetime.now(UTC).isoformat(timespec="seconds")
    recorder = handoff.Recorder()
    if profiling:
        recorder.start()
    began = time.perf_counter()
    try:
        status, main = _boot.execute(program)
    finally:
        handoffs = recorder.stop()
    seconds = time.perf_counter() - began
    if not profiling:
        return status

    _boot.stop()
    snapshot, resolution = resolve.finish(main, looks=not arguments.no_repr, handoffs=handoffs)
    thresholds = findings.Thresholds(min_share=arguments.min_share)
    verdict = findings.judge(
        resolution.objects, resolution.unnamed, findings.baseline(snapshot), thresholds
    )
    # Only a finding the report can't already place is worth a second run: tracemalloc
    # slows the program down and keeps a record of every live allocation.
    wants = origins.wanted(each for each in verdict.findings if not report.placed(each))
    if arguments.origins and wants:
        print(
            "Running the program again with tracemalloc on, for --origins. "
            "This run is not measured.",
            file=sys.stderr,
        )
        found, problem = origins.second_run(command, wants)
        if problem is not None:
            print(f"--origins found nothing: {problem}.", file=sys.stderr)
        objects = [
            replace(entry, created=Created(*found[hex(entry.address)], TRACED))
            if hex(entry.address) in found
            else entry
            for entry in resolution.objects
        ]
        verdict = findings.judge(
            objects, resolution.unnamed, findings.baseline(snapshot), thresholds
        )
    facts = report.RunFacts(
        version=__version__,
        python=interpreter.version_text,
        threads=snapshot["threads"],
        seconds=seconds,
        rate=snapshot["rate"],
        dropped=snapshot["dropped"],
        pinned_any=arguments.pin == _boot.PIN_ANY,
        origins=arguments.origins,
        command=tuple(command),
        interpreter=(
            command[0]
            if _boot.starts_this_interpreter(command[0], sys.executable)
            else sys.executable
        ),
        system=f"{platform.system()} {platform.release()}",
        machine=platform.machine(),
        cpus=os.process_cpu_count() or 0,
        started=started,
    )
    print()
    print(report.render(facts, verdict, everything=arguments.everything))
    if out is not None:
        try:
            document.save(str(out), facts, verdict)
        except OSError as problem:
            print(
                f"Couldn't save the report as {arguments.out}: {problem.strerror or problem}.",
                file=sys.stderr,
            )
            return status or 1
    return status
