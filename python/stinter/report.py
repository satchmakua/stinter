"""Write the report a run ends with (DESIGN.md §6.2).

The wording is part of the design, and tests pin it. This module only turns values
into text: it looks nothing up and measures nothing. `stinter.document` saves the same
values as JSON and reads them back, so a saved report prints as the run printed it.
"""

import math
import re
import shlex
import textwrap
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import PurePath

from stinter.findings import (
    Baseline,
    Sampled,
    Thresholds,
    Verdict,
    cost_ratio,
    mean_ticks,
    overlap,
    share,
)
from stinter.fixes import advise, bytecode_operation
from stinter.handoff import Handed
from stinter.resolve import (
    ATTRIBUTE,
    CLASS_ATTRIBUTE,
    GLOBAL,
    ITEM,
    Created,
    Field,
    Holder,
    Line,
    Resolved,
    Unnamed,
)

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
        system: The kernel the run was measured on, such as ``Linux 6.18.58``; it names
            WSL2 when it is WSL2. Empty when unknown. Not printed: a saved report
            carries it, with the next three, so its numbers say where they were taken.
        machine: The processor architecture, such as ``x86_64``.
        cpus: The processors the program could use; 0 when unknown.
        started: When the run began, as an ISO 8601 time in UTC.
        origins: Whether a second run looked for where the findings were created
            (``--origins``).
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
    system: str = ""
    machine: str = ""
    cpus: int = 0
    started: str = ""
    origins: bool = False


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
    """Say which name holds a finding.

    Args:
        holders: The names the object is reached by (`resolve.Holder`).

    Returns:
        The first holder with its file and line, a count of the others, or a plain
        statement that nothing names it.
    """
    if not holders:
        return "no module global"
    first = holders[0]
    where = PurePath(first.file).name if first.file else f"the module {first.module}"
    if first.kind in (ATTRIBUTE, ITEM):
        root = re.split(r"[.\[]", first.name, maxsplit=1)[0]
        text = f"the {first.kind} {first.name} in {where}"
        if first.line is not None:
            text += f" ({root} is set at line {first.line})"
    else:
        text = f"the {first.kind} {first.name} in {where}"
        if first.line is not None:
            text += f", set at line {first.line}"
    if len(holders) > 1:
        others = "other global" if first.kind == GLOBAL else "other name"
        text += f" (and {plural(len(holders) - 1, others)})"
    return text


def field_text(field: Field) -> str:
    """Describe one field of a finding.

    Args:
        field: The field.

    Returns:
        The attribute and what it holds, such as ``.args (tuple (1,))``, or the item,
        such as ``[1] (float 0.5)``.
    """
    if not field.attribute:
        name = "a field"
    elif field.attribute.startswith("["):
        name = field.attribute
    else:
        name = f".{field.attribute}"
    if field.look is None:
        held = field.type_name
    elif field.look.startswith(f"<{field.type_name} ") and field.look.endswith(">"):
        held = field.look[1:-1]
    else:
        held = f"{field.type_name} {field.look}"
    return f"{name} ({held})"


def handed_to(handed: tuple[Handed, ...]) -> str:
    """Say which call handed a finding to its threads (DESIGN.md §6.3).

    Args:
        handed: The calls, in the order they were made.

    Returns:
        The first call's file and line, what the object was called there and the call
        as written, then a count of the others.
    """
    first = handed[0]
    text = f"threads at {PurePath(first.file).name}:{first.line}"
    if first.argument:
        text += f" as {first.argument}"
    if first.text:
        text += f": {first.text}"
    if len(handed) > 1:
        text += f" (and {plural(len(handed) - 1, 'other call')})"
    return text


NOT_RECORDED = "not recorded; rerun with --origins"
"""What "Created at" says of a finding nothing else places (DESIGN.md §4.4)."""

NOT_FOUND = "not found: no name holds it, so the second run couldn't find it again"
"""What "Created at" says of such a finding when ``--origins`` ran and couldn't place it."""


def created_at(created: Created) -> str:
    """Say where an object was created.

    Args:
        created: Where.

    Returns:
        The file's name and the line.
    """
    return f"{PurePath(created.file).name}:{created.line}"


def placed(found: Resolved) -> bool:
    """Say whether the report gives a line a finding came from.

    Args:
        found: The finding.

    Returns:
        True when a creation line, a hand-off, or the line that binds a global or class
        attribute holding it is known. The line an item's or attribute's holder gives
        binds the global above it, not the object.
    """
    return bool(
        found.created
        or found.handed
        or any(
            holder.line is not None and holder.kind in (GLOBAL, CLASS_ATTRIBUTE)
            for holder in found.holders
        )
    )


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


def ticks(count: float) -> str:
    """Write a number of ticks.

    Args:
        count: The ticks: a median, which is whole, or a mean.

    Returns:
        The count as a whole number from 10 up and wherever it is whole already. Under
        10 a mean keeps two figures, because where the counter is coarse an uncontended
        drop is a fraction of a tick.
    """
    if count >= 10 or count == round(count):
        return f"{round(count):,}"
    return f"{count:.2g}"


def cost(found: Sampled, baseline: Baseline) -> list[str]:
    """Write an object's Cost lines.

    Args:
        found: The object.
        baseline: What its cost is measured against.

    Returns:
        The share of the threads' CPU time, a lower bound, then the ticks one drop
        took beside what one takes uncontended.
    """
    return [
        f"  Cost        at least {at_least(share(found, baseline))} of the threads' CPU time "
        "goes to dropping references to it",
        f"              ({ticks(mean_ticks(found))} ticks per drop on average; "
        f"{ticks(baseline.uncontended)} when uncontended on this machine)",
    ]


def shared_by(found: Sampled) -> str:
    """Write an object's Shared by line.

    Args:
        found: The object.

    Returns:
        How many threads were sampled on it, and how often two or more were at once.
    """
    return (
        f"  Shared by   {plural(found.threads, 'thread')}, two or more of them at once in "
        f"{overlap(found):.0%} of 10 ms windows"
    )


def touched_at(lines: Sequence[Line], samples: int) -> list[str]:
    """Write the source lines that dropped references to an object.

    Args:
        lines: The lines, most sampled first.
        samples: The object's sampled calls.

    Returns:
        At most `MAX_LINES` lines, the first labelled, leaving out any that took under
        `MIN_LINE_SHARE` of the samples.
    """
    shown = [line for line in lines if samples and line.samples / samples >= MIN_LINE_SHARE]
    return [
        f"  {'Touched at' if index == 0 else '':<12}{line_text(line, samples)}"
        for index, line in enumerate(shown[:MAX_LINES])
    ]


def named(found: Resolved, baseline: Baseline) -> list[str]:
    """Write what the report says of any object with a name, finding or not.

    Args:
        found: The object.
        baseline: What its cost is measured against.

    Returns:
        The Object, Held by, Handed to, Created at, Shared by, Cost, Touched at and Also
        hot lines.
    """
    look = f"  {found.look}" if found.look else ""
    lines = [
        f"  Object      {found.type_name}{look}",
        f"  Held by     {held_by(found.holders)}",
        *(labelled("Handed to", handed_to(found.handed)) if found.handed else []),
        *([f"  Created at  {created_at(found.created)}"] if found.created else []),
        shared_by(found),
        *cost(found, baseline),
        *touched_at(found.lines, found.samples),
    ]
    if found.fields:
        fields = ", ".join(field_text(field) for field in found.fields)
        lines.extend(labelled("Also hot", f"its {fields}: same lines", width=FIELDS_WIDTH))
    return lines


def finding(
    found: Resolved,
    number: int,
    of: int,
    baseline: Baseline,
    test: str | None = None,
    *,
    origins: bool = False,
) -> list[str]:
    """Write one finding.

    Args:
        found: The finding.
        number: Its place in the report, from 1.
        of: How many findings the report has.
        baseline: What its cost is measured against.
        test: The command that measures what fixing it is worth, from `try_command`.
        origins: Whether ``--origins`` ran, for what to say when nothing places it.

    Returns:
        The finding's lines, in the layout of DESIGN.md §6.2.
    """
    lines = [f"Finding {number} of {of}: reference-count contention", *named(found, baseline)]
    if not placed(found):
        lines.insert(3, f"  Created at  {NOT_FOUND if origins else NOT_RECORDED}")
    advice = advise(found)
    lines.append("")
    lines.extend(labelled("Why", advice.why, column=6))
    lines.extend(labelled("Fix", advice.fix, column=6))
    if advice.alternative:
        lines.extend(labelled("Or", advice.alternative, column=6))
    if advice.note:
        lines.extend(labelled("Note", advice.note, column=6))
    if test:
        # One line however long: it is there to be copied.
        lines.append(f"  Test  {test}")
    return lines


def bars(thresholds: Thresholds) -> tuple[str, str, str, str, str]:
    """Write each threshold the way the report states it.

    Args:
        thresholds: The thresholds.

    Returns:
        The samples, the threads, the overlap, the cost ratio and the share of CPU
        time, in that order.
    """
    return (
        plural(thresholds.min_samples, "sample"),
        plural(thresholds.min_threads, "thread"),
        f"{thresholds.min_overlap:.0%} overlap",
        f"{thresholds.min_cost_ratio:.1f}x uncontended cost",
        f"{thresholds.min_share * 100:g}% of CPU time",
    )


def thresholds_text(thresholds: Thresholds) -> str:
    """Say which thresholds were applied.

    Args:
        thresholds: The thresholds.

    Returns:
        One sentence listing them.
    """
    return f"Thresholds: {', '.join(bars(thresholds))}."


def short_of(found: Sampled, baseline: Baseline, thresholds: Thresholds) -> str:
    """Say which thresholds a shared object didn't reach.

    Args:
        found: The object. It passed the sample and thread thresholds, or it wouldn't
            be listed.
        baseline: What its cost is measured against.
        thresholds: The thresholds that were applied.

    Returns:
        The thresholds it fell short of, worded as the closing words them.
    """
    _, _, shared_at_once, cost_times, cpu_share = bars(thresholds)
    missed = []
    if overlap(found) < thresholds.min_overlap:
        missed.append(shared_at_once)
    if cost_ratio(found, baseline) < thresholds.min_cost_ratio:
        missed.append(cost_times)
    if share(found, baseline) < thresholds.min_share:
        missed.append(cpu_share)
    return ", ".join(missed)


def uncontended(
    found: Resolved, number: int, of: int, baseline: Baseline, thresholds: Thresholds
) -> list[str]:
    """Write one object that was shared but is not a finding, for ``--all``.

    Args:
        found: The object.
        number: Its place in the list, from 1.
        of: How many the list has.
        baseline: What its cost is measured against.
        thresholds: The thresholds that were applied.

    Returns:
        What a finding says of its object, then the thresholds this one fell short of.
        No advice: there is nothing to fix.
    """
    return [
        f"Shared but uncontended {number} of {of}",
        *named(found, baseline),
        f"  Short of    {short_of(found, baseline, thresholds)}",
    ]


def short_lived(entry: Unnamed, number: int, of: int, baseline: Baseline) -> list[str]:
    """Write one address that passed the thresholds with no object left to name, for ``--all``.

    Args:
        entry: The address and what was sampled there.
        number: Its place in the list, from 1.
        of: How many the list has.
        baseline: What its cost is measured against.

    Returns:
        The type its samples saw, when there is one, and the same Shared by, Cost and
        Touched at lines a finding has.
    """
    kind = entry.type_name or "type not known"
    return [
        f"Short-lived {number} of {of}",
        f"  Object      {kind}, gone before the program ended",
        shared_by(entry),
        *cost(entry, baseline),
        *touched_at(entry.lines, entry.samples),
    ]


LISTED_WITH_ALL = "listed with --all"
"""Where the closing says the objects it only counts can be read."""

LISTED_ABOVE = "listed above"
"""What it says instead in a report that lists them."""


def others(verdict: Verdict, *, everything: bool = False) -> str | None:
    """Count the objects that are not findings, and say where they are listed.

    Args:
        verdict: The run's findings and the rest.
        everything: Whether the report lists them (``--all``).

    Returns:
        One sentence, or None when there are none to count.
    """
    counts = [
        plural(len(group), noun)
        for group, noun in (
            (verdict.uncontended, "shared but uncontended object"),
            (verdict.short_lived, "short-lived object"),
        )
        if group
    ]
    if not counts:
        return None
    verb = "is" if len(verdict.uncontended) + len(verdict.short_lived) == 1 else "are"
    return f"{' and '.join(counts)} {verb} {LISTED_ABOVE if everything else LISTED_WITH_ALL}."


UNSEEN_DROPS = (
    "Some builds of Python drop part of their shared references where Stinter can't see "
    "them; `python -m stinter doctor` checks this one."
)
"""What every report ends with: an object can be missing from it, or counted low, because
of how the interpreter was compiled (DESIGN.md §9)."""

PINNED_ANY = "Hot objects were pinned (--pin), which can change how the program runs."
"""What the closing says when every hot object was pinned."""


def closing(
    verdict: Verdict, dropped: int, *, pinned_any: bool = False, everything: bool = False
) -> str:
    """Write the paragraph the report ends with.

    Args:
        verdict: The run's findings and the rest.
        dropped: Samples that were lost.
        pinned_any: Whether every hot object was pinned (``--pin``).
        everything: Whether the report lists the objects that are not findings
            (``--all``).

    Returns:
        What else was seen, the samples dropped, the thresholds, and what a report can't
        show, as one paragraph.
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
    rest = others(verdict, everything=everything)
    if rest:
        sentences.append(rest)
    if pinned_any:
        sentences.append(PINNED_ANY)
    sentences.append(f"Samples dropped: {dropped:,}.")
    sentences.append(thresholds_text(verdict.thresholds))
    sentences.append(UNSEEN_DROPS)
    return textwrap.fill(
        " ".join(sentences), width=WIDTH, break_long_words=False, break_on_hyphens=False
    )


def render(facts: RunFacts, verdict: Verdict, *, everything: bool = False) -> str:
    """Write the whole report.

    Args:
        facts: The run.
        verdict: Its findings and the rest.
        everything: Whether to list, after the findings, the objects that were shared
            but uncontended and the ones that were gone before they could be named
            (``--all``). The closing only counts them otherwise.

    Returns:
        The report as text, without a trailing newline.
    """
    lines = [header(facts), ""]
    for number, found in enumerate(verdict.findings, 1):
        test = try_command(found, facts.command, facts.interpreter)
        lines.extend(
            finding(
                found,
                number,
                len(verdict.findings),
                verdict.baseline,
                test,
                origins=facts.origins,
            )
        )
        lines.append("")
    if everything:
        for number, found in enumerate(verdict.uncontended, 1):
            lines.extend(
                uncontended(
                    found, number, len(verdict.uncontended), verdict.baseline, verdict.thresholds
                )
            )
            lines.append("")
        for number, entry in enumerate(verdict.short_lived, 1):
            lines.extend(short_lived(entry, number, len(verdict.short_lived), verdict.baseline))
            lines.append("")
    lines.append(
        closing(verdict, facts.dropped, pinned_any=facts.pinned_any, everything=everything)
    )
    return "\n".join(lines)
