"""Report whether this interpreter can be profiled, and why not when it can't.

`stinter doctor` is the plain-language check to run before anything else. It never
patches or changes the interpreter: it reads facts, has the tap work the patch out
without writing it (DESIGN.md §6.7), and gives a verdict.
"""

import textwrap
import threading
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from stinter import __version__, _boot
from stinter._boot import HOOK_TARGET, IMMORTALIZER, Symbol, probe
from stinter.interpreter import Interpreter, current, refusal
from stinter.report import ticks

if TYPE_CHECKING:
    from stinter._tap import Examination


@dataclass(frozen=True, slots=True)
class Diagnosis:
    """The outcome of one doctor run.

    Attributes:
        lines: The report, one printed line per item.
        ready: True when nothing stands in the way of profiling this interpreter.
    """

    lines: tuple[str, ...]
    ready: bool


def _hex(data: bytes) -> str:
    """Write bytes the way a disassembler does.

    Args:
        data: The bytes.

    Returns:
        Two hex digits a byte, with spaces between.
    """
    return data.hex(" ")


def threads_line(threads: int | None, started: int) -> tuple[str, str | None]:
    """Say how many threads the process has, and whether that stops the patch.

    The patch is written while nothing else can be running the function, which the tap
    takes to mean one thread in the whole process (DESIGN.md §6.7).

    Args:
        threads: The threads the kernel lists for this process, or None when its list
            can't be read.
        started: How many of them Python knows it started, the main thread included.

    Returns:
        The line for the report, and the reason the tap would refuse, or None when
        there is exactly one thread.
    """
    if threads is None:
        return (
            "can't be counted: there is no /proc/self/task here",
            "The tap has to see that only one thread is running before it patches, "
            "and this system has no /proc/self/task to count them in.",
        )
    if threads == 1:
        return "1, which is what the patch needs", None
    reason = (
        f"{threads} threads are already running, and the interpreter can only be "
        "patched while there is one."
    )
    if started >= threads:
        reason += (
            " Something started them before Stinter did: a sitecustomize or a .pth "
            "file, most often."
        )
    else:
        theirs = threads - started
        reason += (
            f" Python started {started} of them; the other {theirs} "
            f"{'is' if theirs == 1 else 'are'} not Python's. An emulator such as "
            "qemu-user keeps a thread of its own in the process, and Stinter can't "
            "patch under one."
        )
    return f"{threads} running; the patch needs exactly 1", reason


def inline_drops(examination: Examination) -> tuple[list[str], str | None]:
    """Say whether the interpreter drops shared references where the tap can't see.

    A build optimised across the whole interpreter may carry a copy of the hooked
    function's loop inside a caller (DESIGN.md §9). The tap looked through the
    interpreter's file for that shape.

    Args:
        examination: What the tap's dry run found.

    Returns:
        The report lines, and what to know about this build when a copy was found,
        else None.
    """
    copies = examination["inline_copies"]
    if copies is None:
        if examination["inline_unread"] is None:
            return [], None
        return [f"  Inline drops not looked for: {examination['inline_unread']}"], None
    if not copies:
        return [
            f"  Inline drops none found in the interpreter's "
            f"{examination['inline_functions']:,} functions"
        ], None
    one = len(copies) == 1
    lines = [
        f"  Inline drops {len(copies)} function{'' if one else 's'} "
        f"{'drops' if one else 'drop'} shared references without calling {HOOK_TARGET}:"
    ]
    lines.extend(
        textwrap.wrap(
            ", ".join(sorted(name for name, _ in copies)),
            width=88,
            initial_indent=" " * 15,
            subsequent_indent=" " * 15,
            break_long_words=False,
            break_on_hyphens=False,
        )
    )
    return lines, (
        "One blind spot: this build of the interpreter drops some shared references "
        f"inline, in the function{'' if one else 's'} named above, where the tap can't "
        "see them. An object dropped only there is missed, and one dropped there some "
        "of the time is counted low."
    )


def examined(examination: Examination, started: int) -> tuple[list[str], str | None, str | None]:
    """Write what the tap found when it worked the patch out, and the first obstacle.

    Args:
        examination: What the tap's dry run found.
        started: How many threads Python knows it started.

    Returns:
        The report lines; the reason this interpreter can't be profiled, or None when
        nothing the tap looked at stands in the way; and what to know about it even
        so, or None.
    """
    lines: list[str] = []
    reasons: list[str] = []

    line, reason = threads_line(examination["threads"], started)
    lines.append(f"  Threads      {line}")
    if reason is not None:
        reasons.append(reason)

    if examination["problem"] is not None:
        reasons.append(_boot.sentence(examination["problem"]))

    # A system that forbids changing code refuses the patch's own page too, in vaguer
    # words, so the rule is named first.
    if examination["code_pages"] == "refused":
        reasons.append(
            "This system won't let a program change its own code: making a page of it "
            f"{examination['code_pages_step']} failed (errno "
            f"{examination['code_pages_errno']}), so a security policy forbids it. "
            "Stinter has to write one jump into the interpreter to see its reference "
            "counts."
        )

    patch = examination["patch"]
    if patch is not None:
        lines.append(
            f"  Patch        {_hex(patch['replaced'])} at {patch['address']:#x} would "
            f"become {_hex(patch['jump'])},"
        )
        lines.append(
            f"               a jump to a page at {patch['page']:#x}. Worked out, not written."
        )
    elif examination["patch_refusal"] is not None:
        lines.append(f"  Patch        can't be made: {examination['patch_refusal']}")
        reasons.append(
            _boot.sentence(f"{HOOK_TARGET} can't be patched: {examination['patch_refusal']}")
        )

    if examination["code_pages"] == "changeable":
        lines.append("  Code pages   may be changed here (tried on a copy of the function's page)")
    elif examination["code_pages"] == "refused":
        step, errno = examination["code_pages_step"], examination["code_pages_errno"]
        lines.append(
            f"  Code pages   may not be changed here: making a copy of the function's "
            f"page {step} failed (errno {errno})"
        )
    elif patch is not None:
        lines.append(
            "  Code pages   not tried: the interpreter's file can't be opened and mapped again"
        )
        reasons.append(
            "The interpreter's file can't be opened and mapped again, so changing its code "
            "can't be tried on a copy first, and Stinter won't change what it hasn't tried."
        )

    if examination["calibration_calls"]:
        ghz = examination["ticks_per_second"] / 1e9
        lines.append(
            f"  Timer        {ghz:.2f} GHz; the timing alone costs "
            f"{ticks(examination['timer_cycles'])} ticks, an uncontended drop "
            f"{ticks(examination['uncontended_cycles'])}"
        )
    found, caveat = inline_drops(examination)
    lines.extend(found)
    return lines, (reasons[0] if reasons else None), caveat


def diagnose(
    interpreter: Interpreter,
    symbols: Sequence[Symbol],
    examination: Examination | None = None,
    started: int = 1,
    refused: str | None = None,
) -> Diagnosis:
    """Turn interpreter facts, symbol lookups and the tap's dry run into a verdict.

    Args:
        interpreter: The interpreter being checked.
        symbols: The interpreter functions Stinter needs, as the tap found them.
        examination: What the tap found when it worked the patch out without writing
            it, or None when it wasn't asked: the interpreter is refused before that.
        started: How many threads Python knows it started, the main thread included.
        refused: Why the tap wouldn't look at this process, or None when it did or
            wasn't asked.

    Returns:
        The report lines and whether the interpreter is ready. It is not ready when
        the interpreter is unsupported, a symbol is missing, or the tap's dry run met
        an obstacle; the last line says which, the most basic first. A ready
        interpreter whose build hides some drops from the tap is still ready, and the
        last line says that too.
    """
    lines = [
        f"Stinter {__version__} doctor",
        "",
        f"  Interpreter  {interpreter.describe()}",
        f"  Platform     {interpreter.system} {interpreter.machine}",
    ]
    for symbol in symbols:
        if symbol.address is None:
            lines.append(f"  Symbol       {symbol.name}: not exported by this interpreter")
            continue
        lines.append(f"  Symbol       {symbol.name} at {symbol.address:#x}")
        if symbol.entry:
            lines.append(f"               starts {_hex(symbol.entry)}")

    reason = refusal(interpreter)
    missing = [symbol.name for symbol in symbols if not symbol.found]
    if reason is None and missing:
        reason = (
            f"This interpreter doesn't export {' or '.join(missing)}, which the tap needs. "
            "It may be a build with internal symbols stripped."
        )
    caveat = None
    if examination is not None:
        found, obstacle, caveat = examined(examination, started)
        lines.extend(found)
        if reason is None:
            reason = obstacle
    if reason is None:
        reason = refused
    lines.append("")

    if reason is not None:
        lines.append(f"Not ready. {reason}")
        return Diagnosis(tuple(lines), ready=False)

    lines.append(
        "Ready. Everything the tap hooks is here." if caveat is None else f"Ready. {caveat}"
    )
    return Diagnosis(tuple(lines), ready=True)


def gather() -> Diagnosis:
    """Check the running interpreter.

    The tap is asked to work the patch out only on an interpreter that isn't refused
    already and exports what the tap hooks; otherwise there is nothing to try it on.

    Returns:
        The diagnosis of this interpreter as it is now.
    """
    interpreter = current()
    symbols = [probe(HOOK_TARGET), probe(IMMORTALIZER)]
    examination = None
    refused = None
    if refusal(interpreter) is None and all(symbol.found for symbol in symbols):
        try:
            examination = _boot.examine()
        except _boot.TapRefused as problem:
            refused = str(problem)
    return diagnose(interpreter, symbols, examination, threading.active_count(), refused)


def run() -> int:
    """Check the running interpreter and print the report.

    Returns:
        The process exit status: 0 when the interpreter is ready, 1 when it isn't.
    """
    diagnosis = gather()
    print("\n".join(diagnosis.lines))
    return 0 if diagnosis.ready else 1
