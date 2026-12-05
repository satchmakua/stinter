"""Write the report a run ends with (DESIGN.md §6.2).

The wording is part of the design, and tests pin it. This module only turns values
into text: it looks nothing up and measures nothing.
"""

import math
import shlex
import textwrap
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import PurePath

from stinter.findings import Baseline, Thresholds, Verdict, overlap, share
from stinter.fixes import advise, bytecode_operation
from stinter.resolve import Field, Holder, Line, Resolved

WIDTH = 88
"""The widest a wrapped sentence of the report gets."""

FIELDS_WIDTH = 100
"""The widest the list of a finding's fields gets before it wraps: the room its line of
source already takes."""

MAX_LINES = 5
"""The most source lines listed under one finding."""

MIN_LINE_SHARE = 0.01
"""A source line is listed when at least this share of the finding's samples came from it."""

NOTHING_FOUND = (
    "No reference-count contention found. If the program still doesn't scale, look at "
    "lock waits (samply shows time in `_PyMutex_LockTimed` and "
    "`_PyCriticalSection_BeginSlow`) and at work that isn't parallel."
)
"""What the report says when no object passed the thresholds (DESIGN.md §6.2)."""

PLACEHOLDER = "{threads}"
"""What stands for the thread count in the command a finding's Test line gives."""


@dataclass(frozen=True, slots=True)
class RunFacts:
    """What the report's first line says about the run.

    Attributes:
        version: Stinter's version.
        python: The interpreter's version, such as ``3.15.2``.
        threads: How many threads were sampled at least once.
        seconds: How long the program ran.
        rate: The sampling rate: 1 call in this many.
        dropped: Samples that were lost.
        pinned_any: Whether every hot object was pinned (``--pin``), not only those a
            pin can't change the behaviour of.
        command: The program's command line, as it was given. Empty when unknown; the
            findings then have no Test line.
        interpreter: The word that starts this interpreter, for the Test line.
    """

    version: str
    python: str
    threads: int
    seconds: float
    rate: int
    dropped: int
    pinned_any: bool = False
    command: tuple[str, ...] = ()
    interpreter: str = "python"


def plural(count: int, noun: str) -> str:
    """Write a count with its noun, in the singular for one.

    Args:
        count: How many.
        noun: The noun in the singular; its plural adds an ``s``.

    Returns:
        ``1 thread`` or ``16 threads``.
    """
    return f"{count:,} {noun}" if count == 1 else f"{count:,} {noun}s"


def header(facts: RunFacts) -> str:
    """Write the report's first line.

    Args:
        facts: The run.

    Returns:
        Stinter's version, the interpreter, the threads, the run time and the rate.
    """
    return (
        f"Stinter {facts.version} · python {facts.python} free-threaded · "
        f"{plural(facts.threads, 'thread')} · {facts.seconds:.1f} s · "
        f"1 in {facts.rate} shared decrements sampled"
    )


def held_by(holders: tuple[Holder, ...]) -> str:
    """Say which global holds a finding.

    Args:
        holders: The module globals that refer to the object.

    Returns:
        The first holder with its file and line, a count of the others, or a plain
        statement that no module global holds it.
    """
    if not holders:
        return "no module global"
    first = holders[0]
    where = PurePath(first.file).name if first.file else f"the module {first.module}"
    text = f"the global {first.name} in {where}"
    if first.line is not None:
        text += f", set at line {first.line}"
    if len(holders) > 1:
        text += f" (and {plural(len(holders) - 1, 'other global')})"
    return text


def field_text(field: Field) -> str:
    """Describe one field of a finding.

    Args:
        field: The field.

    Returns:
        The attribute and what it holds, such as ``.args (tuple (1,))``.
    """
    name = f".{field.attribute}" if field.attribute else "a field"
    if field.look is None:
        held = field.type_name
    elif field.look.startswith(f"<{field.type_name} ") and field.look.endswith(">"):
        held = field.look[1:-1]
    else:
        held = f"{field.type_name} {field.look}"
    return f"{name} ({held})"


def line_text(line: Line, total: int) -> str:
    """Describe one source line of a finding.

    Args:
        line: The line.
        total: The finding's sampled calls.

    Returns:
        The file and line, the expression, the threads, its share of the samples, and
        who dropped the reference: a named C function or a bytecode operation.
    """
    parts = [f"{PurePath(line.file).name}:{line.line}"]
    if line.text:
        parts.append(line.text)
    parts.append(plural(line.threads, "thread"))
    parts.append(f"{line.samples / total:.0%} of samples" if total else "0% of samples")
    operation = bytecode_operation(line.caller)
    if operation:
        parts.append(f"bytecode: {operation}")
    elif operation is None and line.caller:
        parts.append(f"inside C: {line.caller}")
    return "   ".join(parts)


def labelled(
    label: str, text: str, indent: int = 2, column: int = 12, width: int = WIDTH
) -> list[str]:
    """Wrap text under a label, continuation lines aligned with the first.

    Args:
        label: The label that starts the first line.
        text: The text to wrap.
        indent: Spaces before the label.
        column: How wide the label's column is.
        width: The widest a line may get.

    Returns:
        The wrapped lines.
    """
    first = " " * indent + label.ljust(column)
    return textwrap.wrap(
        text,
        width=width,
        initial_indent=first,
        subsequent_indent=" " * len(first),
        break_long_words=False,
        break_on_hyphens=False,
    )


def try_command(found: Resolved, command: Sequence[str], interpreter: str) -> str | None:
    """Write the `stinter try` command that measures what fixing a finding is worth.

    The thread count in the program's command line is the one argument that equals
    the number of threads sharing the object; it becomes ``{threads}``. When no
    argument does, or several do, the command is given as it was run, with a note.

    Args:
        found: The finding.
        command: The program's command line, as it was given.
        interpreter: The word that starts this interpreter.

    Returns:
        The command, or None when no module global holds the object (`try` reaches
        objects through one) or the program's command line isn't known.
    """
    if not found.holders or not command:
        return None
    holder = found.holders[0]
    module = holder.module
    if module == "__main__" and holder.file and PurePath(holder.file).stem.isidentifier():
        module = PurePath(holder.file).stem
    words = list(command)
    places = [index for index, word in enumerate(words) if word == str(found.threads)]
    if len(places) == 1:
        words[places[0]] = PLACEHOLDER
    program = " ".join(word if word == PLACEHOLDER else shlex.quote(word) for word in words)
    text = (
        f"{shlex.quote(interpreter)} -m stinter try --immortal {module}:{holder.name} -- {program}"
    )
    if len(places) != 1:
        text += f"   (with {PLACEHOLDER} where the thread count goes)"
    return text


def at_least(part: float) -> str:
    """Write a share as a percentage that never claims more than was measured.

    Args:
        part: The share, from 0 to 1.

    Returns:
        The share rounded down: to a whole percent from 10% up, to a tenth below.
    """
    percent = part * 100
    if percent >= 10:
        return f"{math.floor(percent)}%"
    return f"{math.floor(percent * 10) / 10:g}%"


def cost(found: Resolved, baseline: Baseline) -> list[str]:
    """Write a finding's Cost lines.

    Args:
        found: The finding.
        baseline: What its cost is measured against.

    Returns:
        The share of the threads' CPU time, a lower bound, then the ticks one drop
        took beside what one takes uncontended.
    """
    return [
        f"  Cost        at least {at_least(share(found, baseline))} of the threads' CPU time "
        "goes to dropping references to it",
        f"              ({found.median_cycles:,} ticks per drop; {baseline.uncontended:,} when "
        "uncontended on this machine)",
    ]


def finding(
    found: Resolved, number: int, of: int, baseline: Baseline, test: str | None = None
) -> list[str]:
    """Write one finding.

    Args:
        found: The finding.
        number: Its place in the report, from 1.
        of: How many findings the report has.
        baseline: What its cost is measured against.
        test: The command that measures what fixing it is worth, from `try_command`.

    Returns:
        The finding's lines, in the layout of DESIGN.md §6.2.
    """
    look = f"  {found.look}" if found.look else ""
    lines = [
        f"Finding {number} of {of}: reference-count contention",
        f"  Object      {found.type_name}{look}",
        f"  Held by     {held_by(found.holders)}",
        f"  Shared by   {plural(found.threads, 'thread')}, two or more of them at once in "
        f"{overlap(found):.0%} of 10 ms windows",
        *cost(found, baseline),
    ]
    shown = [
        line
        for line in found.lines
        if found.samples and line.samples / found.samples >= MIN_LINE_SHARE
    ][:MAX_LINES]
    for index, line in enumerate(shown):
        label = "Touched at" if index == 0 else ""
        lines.append(f"  {label:<12}{line_text(line, found.samples)}")
    if found.fields:
        fields = ", ".join(field_text(field) for field in found.fields)
        lines.extend(labelled("Also hot", f"its {fields}: same lines", width=FIELDS_WIDTH))
    advice = advise(found)
    lines.append("")
    lines.extend(labelled("Why", advice.why, column=6))
    lines.extend(labelled("Fix", advice.fix, column=6))
    lines.extend(labelled("Or", advice.alternative, column=6))
    if advice.note:
        lines.extend(labelled("Note", advice.note, column=6))
    if test:
        # One line however long: it is there to be copied.
        lines.append(f"  Test  {test}")
    return lines


def thresholds_text(thresholds: Thresholds) -> str:
    """Say which thresholds were applied.

    Args:
        thresholds: The thresholds.

    Returns:
        One sentence listing them.
    """
    return (
        f"Thresholds: {plural(thresholds.min_samples, 'sample')}, "
        f"{plural(thresholds.min_threads, 'thread')}, {thresholds.min_overlap:.0%} overlap, "
        f"{thresholds.min_cost_ratio:.1f}x uncontended cost, "
        f"{thresholds.min_share * 100:g}% of CPU time."
    )


PINNED_ANY = "Hot objects were pinned (--pin), which can change how the program runs."
"""What the closing says when every hot object was pinned."""


def closing(verdict: Verdict, dropped: int, *, pinned_any: bool = False) -> str:
    """Write the paragraph the report ends with.

    Args:
        verdict: The run's findings and the rest.
        dropped: Samples that were lost.
        pinned_any: Whether every hot object was pinned (``--pin``).

    Returns:
        What else was seen, the samples dropped, and the thresholds, as one paragraph.
    """
    sentences = []
    if verdict.findings:
        sentences.append("Nothing else passed the thresholds.")
    elif verdict.short_lived:
        busiest = verdict.short_lived[0]
        kind = busiest.type_name or "object of a type that is gone too"
        where = ""
        if busiest.lines:
            first = busiest.lines[0]
            where = f", touched at {PurePath(first.file).name}:{first.line}"
        fate = (
            "died too soon to be pinned"
            if pinned_any
            else "didn't outlive the run, so nothing was left to name"
        )
        sentences.append(
            "No finding has a name: "
            f"{plural(len(verdict.short_lived), 'object')} passed the thresholds but "
            f"{fate}. The busiest is a {kind}{where}."
        )
        if not pinned_any:
            sentences.append(
                "--pin keeps such objects alive to be named, and can change how the program runs."
            )
    else:
        sentences.append(NOTHING_FOUND)
    if verdict.findings and (verdict.uncontended or verdict.short_lived):
        sentences.append(
            f"{plural(len(verdict.uncontended), 'shared but uncontended object')} and "
            f"{plural(len(verdict.short_lived), 'short-lived object')} are not shown."
        )
    if pinned_any:
        sentences.append(PINNED_ANY)
    sentences.append(f"Samples dropped: {dropped:,}.")
    sentences.append(thresholds_text(verdict.thresholds))
    return textwrap.fill(
        " ".join(sentences), width=WIDTH, break_long_words=False, break_on_hyphens=False
    )


def render(facts: RunFacts, verdict: Verdict) -> str:
    """Write the whole report.

    Args:
        facts: The run.
        verdict: Its findings and the rest.

    Returns:
        The report as text, without a trailing newline.
    """
    lines = [header(facts), ""]
    for number, found in enumerate(verdict.findings, 1):
        test = try_command(found, facts.command, facts.interpreter)
        lines.extend(finding(found, number, len(verdict.findings), verdict.baseline, test))
        lines.append("")
    lines.append(closing(verdict, facts.dropped, pinned_any=facts.pinned_any))
    return "\n".join(lines)
