"""Report whether this interpreter can be profiled, and why not when it can't.

`stinter doctor` is the plain-language check to run before anything else. It never
patches or changes the interpreter; it reads facts and gives a verdict.
"""

from collections.abc import Sequence
from dataclasses import dataclass

from stinter import __version__
from stinter._boot import HOOK_TARGET, IMMORTALIZER, Symbol, probe
from stinter.interpreter import Interpreter, current, refusal


@dataclass(frozen=True, slots=True)
class Diagnosis:
    """The outcome of one doctor run.

    Attributes:
        lines: The report, one printed line per item.
        ready: True when nothing stands in the way of profiling this interpreter.
    """

    lines: tuple[str, ...]
    ready: bool


def diagnose(interpreter: Interpreter, symbols: Sequence[Symbol]) -> Diagnosis:
    """Turn interpreter facts and symbol lookups into a report and a verdict.

    Args:
        interpreter: The interpreter being checked.
        symbols: The interpreter functions Stinter needs, as the tap found them.

    Returns:
        The report lines and whether the interpreter is ready. It is not ready when
        the interpreter is unsupported or any symbol is missing; the last line says
        which.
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
            lines.append(f"               starts {symbol.entry.hex(' ')}")
    lines.append("")

    reason = refusal(interpreter)
    missing = [symbol.name for symbol in symbols if not symbol.found]
    if reason is None and missing:
        reason = (
            f"This interpreter doesn't export {' or '.join(missing)}, which the tap needs. "
            "It may be a build with internal symbols stripped."
        )
    if reason is not None:
        lines.append(f"Not ready. {reason}")
        return Diagnosis(tuple(lines), ready=False)

    lines.append(
        "Ready. Everything the tap hooks is here. This build only looks; the sampler "
        "isn't in it yet."
    )
    return Diagnosis(tuple(lines), ready=True)


def run() -> int:
    """Check the running interpreter and print the report.

    Returns:
        The process exit status: 0 when the interpreter is ready, 1 when it isn't.
    """
    diagnosis = diagnose(current(), [probe(HOOK_TARGET), probe(IMMORTALIZER)])
    print("\n".join(diagnosis.lines))
    return 0 if diagnosis.ready else 1
