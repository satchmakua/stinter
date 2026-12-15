"""Rerun the whole benchmark and rewrite the results page from what it measured.

Run it with the free-threaded interpreter to measure, from the repository's root::

    python bench/hunt.py [--only r1,pydantic] [--quick] [--load COMMAND]

For every program in DESIGN.md §7.1 it measures the curve as the program is written and,
where there is one, with its fix; runs ``stinter run`` at the most threads; runs
``stinter try --immortal`` on each finding a module global holds; and checks the controls
for findings, which they must not have. R4 is chosen as it goes: each of `ftscalingbench`'s
benchmarks is measured at one thread and at the most, and one that doesn't reach a quarter
of perfect scaling (`SCALES`) is hunted in like the other programs; the rest are controls.

What it measured goes to ``data/cpython-<version>.json`` under the output folder, one file
per interpreter, merged by program name so ``--only`` reruns a part. Then every chart is
drawn again as SVG and ``README.md`` is rewritten from all the data files there, so a run on
3.15t and one on 3.14t both end up on the page.

Nothing here judges a finding: the findings are what ``stinter run`` printed, and the gains
are what ``stinter try`` measured. The page only marks a gain under 10% at the most threads
as a false finding (DESIGN.md §7.2).
"""

import argparse
import json
import os
import platform
import re
import subprocess
import sys
import tempfile
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PurePath
from typing import NotRequired, TypedDict

from stinter import curve, document, findings
from stinter.resolve import Resolved

BENCH = Path(__file__).resolve().parent
"""This folder: the programs, and the default output under ``results/``."""

FORMAT = "stinter.hunt/1"
"""The data files' format name."""

RATE = r"calls/s=([\d.]+)M"
"""What every program prints its rate as: millions of calls a second."""

SCALES = 0.25
"""The share of perfect scaling below which an `ftscalingbench` benchmark is in R4.

At 16 threads that is a speedup of 4x. On my machine the benchmarks that scale reach 6.2x to
9.3x there and the ones that don't 0.1x to 0.5x, so any bar between the two gives the same
split.
"""

WORTH = 1.10
"""The least gain at the most threads that counts a finding as real (DESIGN.md §7.2)."""

REPRODUCER = "reproducer"
"""A program with a known contended object, or R2's known lock waits."""

LIBRARY = "library"
"""A library's benchmark, the hunt proper."""

R4 = "r4"
"""One of `ftscalingbench`'s benchmarks; in R4 or a control, as its scaling says."""

CONTROL = "control"
"""A program that must have no finding."""

AS_WRITTEN = "as written"
"""The curve of the program as it is."""

FIXED = "fixed"
"""The curve of the program with its fix."""

HARNESS = ("{mode}", "{seconds}", "{threads}")
"""The arguments of every program on `_harness`."""


@dataclass(frozen=True)
class Program:
    """One program the hunt runs.

    Attributes:
        name: Its short name, for ``--only``, the data file and the chart's file.
        title: Its heading on the page.
        script: Its file in this folder.
        before: The mode that runs it as written.
        after: The mode with the fix, or None when it has none.
        about: What it does and what is shared, for the page.
        fix: What ``after`` changes, for the page; empty without one.
        group: `REPRODUCER`, `LIBRARY`, `R4` or `CONTROL`.
        words: Its arguments, with ``{mode}``, ``{seconds}``, ``{threads}`` and
            ``{points}`` where those go.
    """

    name: str
    title: str
    script: str
    before: str
    after: str | None
    about: str
    fix: str
    group: str
    words: tuple[str, ...] = HARNESS


# What "none" is worth, under the summary. These shares are not this program's: they were
# counted once with uprobes, and DESIGN.md section 9 has the table and how it was taken.
UNSEEN = (
    'A finding of "none" means no object passed Stinter\'s thresholds, not that no '
    "reference count is fought over. Every build of CPython measured here drops some "
    "shared references inside other functions, where Stinter can't count them "
    "([DESIGN.md](../../DESIGN.md), section 9). Counted with uprobes on 2026-12-14, on "
    "the same machine and builds at 8 threads: on 3.15.2 that is under 1% of the shared "
    "drops of R1, R2 and `deepcopy`, a third of Jinja2's and half of pydantic's; on "
    "3.14.10 it is 98% of R1's and of msgspec's and about half of R2's, pydantic's and "
    "`deepcopy`'s. So R1's and msgspec's \"none\" on 3.14.10 says Stinter couldn't look, "
    "not that it looked and found nothing.",
)

PROGRAMS = (
    Program(
        "r1",
        "R1: one functools.partial",
        "r1_partial.py",
        "shared",
        "perthread",
        "Every thread calls one module-level `functools.partial` "
        "([CPython issue 159157](https://github.com/python/cpython/issues/159157)).",
        "a partial per thread over the thread's own copy of the function",
        REPRODUCER,
    ),
    Program(
        "r2",
        "R2: modern-di's singleton",
        "r2_modern_di.py",
        "shared",
        "isolated",
        "Every thread resolves one singleton from one modern-di 3.4.0 container "
        "([modern-di issue 435](https://github.com/modern-python/modern-di/issues/435)). "
        "Its threads wait on locks more than they fight over counters (DESIGN.md §9), so "
        "its report has no finding, or a few at the edge of the thresholds.",
        "a container, provider and singleton per thread",
        REPRODUCER,
    ),
    Program(
        "r3",
        "R3: nearest neighbour",
        "r3_nearest.py",
        "shared",
        "own-all",
        "Threads search one list of 3-D points for the nearest to one query point, as in "
        "[the forum thread](https://discuss.python.org/t/slower-performance-with-disable-gil-"
        "on-threaded-nearest-neighbor-benchmark-10m-points/95365). The rate is distance "
        "checks a second.",
        "each thread reads its own copy of the query point and a slice of the points made "
        "for itself",
        REPRODUCER,
        ("{mode}", "{threads}", "--points", "{points}"),
    ),
    Program(
        "pydantic",
        "pydantic 2.14.4",
        "lib_pydantic.py",
        "shared",
        "perthread",
        "Every thread validates its own copy of one JSON order through one module-level "
        "`TypeAdapter`, as a web server's request threads share one model's validator.",
        "a `TypeAdapter` per thread",
        LIBRARY,
    ),
    Program(
        "msgspec",
        "msgspec 0.23.0",
        "lib_msgspec.py",
        "shared",
        "perthread",
        "Every thread decodes its own copy of one JSON order into `Struct` types through one "
        "module-level `Decoder`.",
        "a `Decoder` per thread",
        LIBRARY,
    ),
    Program(
        "jinja2",
        "Jinja2 3.1.6 with MarkupSafe 3.0.4",
        "lib_jinja2.py",
        "shared",
        "perthread",
        "Every thread renders one page through one module-level `Environment` and compiled "
        "`Template`, with autoescaping on.",
        "an `Environment` and compiled template per thread",
        LIBRARY,
    ),
    Program(
        "local",
        "A control: thread-local arithmetic",
        "local_compute.py",
        "local",
        None,
        "Each thread folds a list of floats only it has into a running sum. Nothing is "
        "shared, so the report must have no finding.",
        "",
        CONTROL,
    ),
)
"""Every program but R4's, in the page's order."""


def ftscaling() -> tuple[Program, ...]:
    """List `ftscalingbench`'s benchmarks as programs.

    Returns:
        One program per benchmark `bench/r4_ftscaling.py` runs, in its order.
    """
    import r4_ftscaling  # here, so the vendored benchmarks load only when R4 is wanted

    return tuple(
        Program(
            f"r4-{name}",
            f"ftscalingbench: {name}",
            "r4_ftscaling.py",
            name,
            None,
            f"CPython's `{name}` scaling benchmark, called over and over by every thread.",
            "",
            R4,
        )
        for name in r4_ftscaling.MODES
    )


@dataclass(frozen=True)
class Settings:
    """How hard the hunt measures.

    Attributes:
        threads: The thread counts of every curve; the most is where ``run`` and the
            gains are taken.
        repeat: Measured runs per point, after one warm-up.
        seconds: How long each run of a harness program lasts.
        points: How many points R3 searches.
        tries: The most findings per program to measure with ``try``.
    """

    threads: tuple[int, ...] = curve.DEFAULT_THREADS
    repeat: int = curve.DEFAULT_REPEAT
    seconds: float = 2.0
    points: int = 10_000_000
    tries: int = 3


QUICK = Settings(threads=(1, 4), repeat=1, seconds=0.3, points=200_000, tries=1)
"""``--quick``: enough to see that every step runs, not to measure anything."""


class Point(TypedDict):
    """One thread count of a curve.

    Attributes:
        threads: The thread count.
        rate: The median rate, millions of calls a second.
        samples: Every measured run's rate.
    """

    threads: int
    rate: float
    samples: list[float]


class Tried(TypedDict):
    """One thread count of a ``try``.

    Attributes:
        threads: The thread count.
        before: The program as it is.
        immortal: The same with the finding immortal.
    """

    threads: int
    before: float
    immortal: float


class Finding(TypedDict):
    """One finding of ``stinter run``, and what ``try`` measured it worth.

    Attributes:
        name: How the report names it: its first holder, or its type.
        type: Its type.
        share: The lower bound on the threads' CPU time its drops took, 0 to 1.
        target: What ``try --immortal`` was given, or None when nothing holds it.
        immortal: The line ``try`` printed on what it made immortal; empty when not tried.
        tried: The ``try`` rows; empty when not tried.
        problem: Why ``try`` didn't measure it, or None.
    """

    name: str
    type: str
    share: float
    target: str | None
    immortal: str
    tried: list[Tried]
    problem: str | None


class Result(TypedDict):
    """Everything measured on one program.

    Attributes:
        name: The program's name.
        load: The processor load in percent when it started, or None when unknown.
        curves: `AS_WRITTEN`, and `FIXED` where there is a fix, each a list of points.
        findings: What ``stinter run`` found on the program as written.
        fixed_findings: Findings on the fixed program, which should have none; None when
            it wasn't run.
        problem: Why a step failed, or None.
        commit: The repository's commit it was measured at; absent in data written before
            a partial run kept the results it didn't rerun.
        date: When it was measured, as an ISO 8601 date; absent the same way.
    """

    name: str
    load: float | None
    curves: dict[str, list[Point]]
    findings: list[Finding]
    fixed_findings: list[Finding] | None
    problem: str | None
    commit: NotRequired[str]
    date: NotRequired[str]


class Measured(TypedDict):
    """The `Settings` a data file was measured with.

    Attributes:
        threads: The thread counts.
        repeat: Measured runs per point.
        seconds: How long each run lasted.
        points: How many points R3 searched.
        tries: The most findings per program measured with ``try``.
    """

    threads: list[int]
    repeat: int
    seconds: float
    points: int
    tries: int


class Dataset(TypedDict):
    """One interpreter's hunt: where it ran, how, and every program's result.

    Attributes:
        format: `FORMAT`.
        python: The interpreter's version, such as ``3.15.2``.
        system: The kernel, such as ``Linux 6.18.58.1-microsoft-standard-WSL2``.
        machine: The processor architecture.
        processor: The processor's model name, or empty when unknown.
        cpus: The processors the hunt could use.
        commit: The repository's commit at the latest run, or empty when unknown.
        date: When the latest run finished, as an ISO 8601 date.
        settings: How it was measured.
        results: Every program's result, by name.
    """

    format: str
    python: str
    system: str
    machine: str
    processor: str
    cpus: int
    commit: str
    date: str
    settings: Measured
    results: dict[str, Result]


# ---------------------------------------------------------------------------- pure parts


TRY_ROW = re.compile(r"^\s*(\d+)\s+([\d,.]+)\s+([\d,.]+)\s+[\d.]+x\s*$")
"""A row of ``stinter try``'s table: threads, before, immortal, gain."""


def parse_tried(output: str) -> list[Tried]:
    """Read the rows of the table ``stinter try`` printed.

    Args:
        output: What it printed.

    Returns:
        Each row's thread count and both rates, in order.
    """
    rows: list[Tried] = []
    for line in output.splitlines():
        match = TRY_ROW.match(line)
        if match:
            rows.append(
                Tried(
                    threads=int(match.group(1)),
                    before=float(match.group(2).replace(",", "")),
                    immortal=float(match.group(3).replace(",", "")),
                )
            )
    return rows


def immortal_line(output: str) -> str:
    """Find the line where ``stinter try`` says what it made immortal.

    Args:
        output: What it printed.

    Returns:
        That line, or empty when there is none.
    """
    return next((line for line in output.splitlines() if line.startswith("Immortal:")), "")


def target_of(found: Resolved, script: str) -> str | None:
    """Write the ``--immortal`` target that reaches a finding, as the report's Test line does.

    Args:
        found: The finding.
        script: The program's file, whose module ``__main__`` is.

    Returns:
        ``module:name`` through its first holder, or None when nothing holds it.
    """
    if not found.holders:
        return None
    holder = found.holders[0]
    module = PurePath(script).stem if holder.module == "__main__" else holder.module
    return f"{module}:{holder.name}"


def speedup(points: Sequence[Point]) -> float | None:
    """Compare a curve's last point with its first.

    Args:
        points: The curve, fewest threads first.

    Returns:
        The rate at the most threads over the rate at the fewest, or None when there
        aren't two points.
    """
    if len(points) < 2 or points[0]["rate"] <= 0:
        return None
    return points[-1]["rate"] / points[0]["rate"]


def gain(finding: Finding) -> float | None:
    """Read what making a finding immortal was worth at the most threads.

    Args:
        finding: The finding.

    Returns:
        Immortal over before at the last row of its ``try``, or None when not tried.
    """
    if not finding["tried"] or finding["tried"][-1]["before"] <= 0:
        return None
    last = finding["tried"][-1]
    return last["immortal"] / last["before"]


def processor_name(cpuinfo: str) -> str:
    """Read the processor's model name.

    Args:
        cpuinfo: The text of ``/proc/cpuinfo``.

    Returns:
        The first ``model name``, or empty when there is none.
    """
    for line in cpuinfo.splitlines():
        key, _, value = line.partition(":")
        if key.strip() == "model name":
            return value.strip()
    return ""


def head_commit(git: Path) -> str:
    """Read the commit checked out, from the repository's files rather than through git.

    Args:
        git: The repository's ``.git`` folder.

    Returns:
        The commit's hash, or empty when it can't be read.
    """
    try:
        head = (git / "HEAD").read_text().strip()
        if not head.startswith("ref: "):
            return head
        ref = head.removeprefix("ref: ")
        loose = git / ref
        if loose.exists():
            return loose.read_text().strip()
        for line in (git / "packed-refs").read_text().splitlines():
            commit, _, name = line.partition(" ")
            if name == ref:
                return commit
    except OSError:
        pass
    return ""


def merge(old: Dataset | None, new: Dataset) -> Dataset:
    """Put a run's results over the ones an earlier run of the same interpreter left.

    Args:
        old: The data file as it was, or None.
        new: What this run measured.

    Returns:
        ``new``, with the programs it didn't run kept from ``old``, each still saying the
        commit and date it was measured at.
    """
    if old is None:
        return new
    kept: dict[str, Result] = {}
    for name, result in old["results"].items():
        stamped = result.copy()
        stamped.setdefault("commit", old["commit"])
        stamped.setdefault("date", old["date"])
        kept[name] = stamped
    merged = new.copy()
    merged["results"] = {**kept, **new["results"]}
    return merged


def provenance(data: Dataset) -> str:
    """Say when and at which commit an interpreter's programs were measured.

    A partial run keeps the programs it didn't rerun, so one data file can hold results
    from several runs; each is named with the programs measured at it.

    Args:
        data: The interpreter's data.

    Returns:
        Such as ``measured 2026-12-06 ... at commit `4133a25```, without the processor.
    """
    runs: dict[tuple[str, str], list[str]] = {}
    for name, result in data["results"].items():
        when = (result.get("date", data["date"]), result.get("commit", data["commit"]))
        runs.setdefault(when, []).append(name)
    if len(runs) <= 1:
        date, commit = next(iter(runs), (data["date"], data["commit"]))
        at = f" at commit `{commit[:7]}`" if commit else ""
        return f"measured {date}{at}"
    short = {program.name: program.title.split(":")[0].split()[0] for program in PROGRAMS}
    short.update({program.name: "the control" for program in PROGRAMS if program.group == CONTROL})
    parts = []
    for (date, commit), names in sorted(runs.items()):
        named = [short.get(name, name) for name in names if not name.startswith("r4-")]
        if any(name.startswith("r4-") for name in names):
            named.append("R4")
        at = f" at commit `{commit[:7]}`" if commit else ""
        parts.append(f"{', '.join(named)} on {date}{at}")
    return "measured " + "; ".join(parts)


def version_key(version: str) -> tuple[int, ...]:
    """Make a CPython version sortable.

    Args:
        version: Such as ``3.15.2``.

    Returns:
        Its numbers.
    """
    return tuple(int(part) for part in re.findall(r"\d+", version))


def plural(count: int, noun: str) -> str:
    """Count something in words.

    Args:
        count: How many.
        noun: The thing, singular.

    Returns:
        Such as ``1 run`` or ``5 runs``.
    """
    return f"{count} {noun}" if count == 1 else f"{count} {noun}s"


def chart_name(program: str, python: str) -> str:
    """Name a program's chart for one interpreter.

    Args:
        program: The program's name.
        python: The interpreter's version.

    Returns:
        The SVG's file name, under ``svg/``.
    """
    return f"{program}-{python}.svg"


def rate(value: float) -> str:
    """Format a rate for the page.

    Args:
        value: Millions of calls a second.

    Returns:
        As ``stinter curve`` prints it.
    """
    return curve.format_value(value)


def times(value: float | None) -> str:
    """Format a speedup or a gain for the page.

    Args:
        value: The ratio, or None.

    Returns:
        Such as ``7.72x``, or a dash.
    """
    return "–" if value is None else f"{value:.2f}x"


def verdict(finding: Finding) -> str:
    """Say what ``try`` made of a finding.

    Args:
        finding: The finding.

    Returns:
        ``real`` at a gain of at least `WORTH` to two places, as the page prints it,
        ``false`` under it, or why it wasn't measured.
    """
    worth = gain(finding)
    if worth is None:
        if finding["target"] is None:
            return "not tried: no module global holds it"
        return f"not tried: {finding['problem']}" if finding["problem"] else "not tried"
    return "real" if round(worth, 2) >= WORTH else "false: under 10%"


def control_verdict(finding: Finding) -> str:
    """Say what a finding on a control is.

    Args:
        finding: The finding.

    Returns:
        Its name and gain, then ``shared by the fix too`` when making it immortal gained
        at least `WORTH` (the fix leaves it shared, so the threads still fight over it),
        else ``a false finding``.
    """
    worth = gain(finding)
    if worth is not None and round(worth, 2) >= WORTH:
        return f"`{finding['name']}`, {times(worth)}: shared by the fix too"
    measured = "" if worth is None else f", {times(worth)}"
    return f"`{finding['name']}`{measured}: a false finding"


def by_program(datasets: Sequence[Dataset]) -> dict[str, list[tuple[Dataset, Result]]]:
    """Gather every interpreter's result for each program.

    Args:
        datasets: The data files, newest interpreter first.

    Returns:
        Each program's name, with the interpreters that ran it and their results.
    """
    gathered: dict[str, list[tuple[Dataset, Result]]] = {}
    for data in datasets:
        for name, result in data["results"].items():
            gathered.setdefault(name, []).append((data, result))
    return gathered


def in_r4(result: Result) -> bool:
    """Tell whether an `ftscalingbench` benchmark is in R4 on the interpreter it ran on.

    Args:
        result: The benchmark's result.

    Returns:
        True when its speedup at the most threads is under `SCALES` of the thread count.
    """
    points = result["curves"].get(AS_WRITTEN, [])
    scaled = speedup(points)
    return scaled is not None and scaled < SCALES * points[-1]["threads"] / points[0]["threads"]


def where(data: Dataset) -> str:
    """Say where and how one interpreter's numbers were measured.

    Args:
        data: The interpreter's data.

    Returns:
        One list item for the page.
    """
    settings = data["settings"]
    counts = ", ".join(str(count) for count in settings["threads"])
    loads = [result["load"] for result in data["results"].values() if result["load"] is not None]
    load = (
        f" Processor load when each program started: {min(loads):.0f}% to {max(loads):.0f}%."
        if loads
        else ""
    )
    return (
        f"- **CPython {data['python']}**, free-threaded, on "
        f"{data['processor'] or data['machine']} ({data['cpus']} CPUs), "
        f"{data['system']}; {provenance(data)}. Threads {counts}; every point is the median of "
        f"{plural(settings['repeat'], 'run')} of {settings['seconds']:g} s after one warm-up "
        f"(R3: {settings['points']:,} points, timed by itself).{load}"
    )


def summary_rows(gathered: dict[str, list[tuple[Dataset, Result]]]) -> list[str]:
    """Write the summary table's rows: each program's scaling, as written and fixed.

    Args:
        gathered: `by_program`'s result.

    Returns:
        The rows, in the page's order of programs.
    """
    rows = []
    for program in PROGRAMS:
        for data, result in gathered.get(program.name, []):
            written = result["curves"].get(AS_WRITTEN, [])
            fixed = result["curves"].get(FIXED, [])
            found = ", ".join(each["name"] for each in result["findings"]) or "none"
            rows.append(
                f"| {program.title} | {data['python']} | "
                + (f"{rate(written[-1]['rate'])}, {times(speedup(written))}" if written else "–")
                + " | "
                + (f"{rate(fixed[-1]['rate'])}, {times(speedup(fixed))}" if fixed else "–")
                + f" | {found} |"
            )
    return rows


def finding_rows(
    gathered: dict[str, list[tuple[Dataset, Result]]], titles: dict[str, str]
) -> list[str]:
    """Write a row for every finding on a program that isn't a control.

    Args:
        gathered: `by_program`'s result.
        titles: Each program's title, by name.

    Returns:
        The rows: program, interpreter, object, type, share, gain, verdict.
    """
    rows = []
    for name, runs in gathered.items():
        for data, result in runs:
            if name == "local" or (name.startswith("r4-") and not in_r4(result)):
                continue
            for each in result["findings"]:
                rows.append(
                    f"| {titles.get(name, name)} | {data['python']} | `{each['name']}` | "
                    f"`{each['type']}` | {each['share']:.1%} | {times(gain(each))} | "
                    f"{verdict(each)} |"
                )
    return rows


def control_rows(
    gathered: dict[str, list[tuple[Dataset, Result]]], titles: dict[str, str]
) -> list[str]:
    """Write a row for every control: the fixed programs, the local control, and R4's rest.

    Args:
        gathered: `by_program`'s result.
        titles: Each program's title, by name.

    Returns:
        The rows: program, interpreter, its findings (none is right), each with what
        ``try`` made of it.
    """
    rows = []
    for name, runs in gathered.items():
        for data, result in runs:
            if result["fixed_findings"] is not None:
                found = result["fixed_findings"]
                label = f"{titles.get(name, name)}, fixed"
            elif name == "local" or (name.startswith("r4-") and not in_r4(result)):
                found = result["findings"]
                label = titles.get(name, name)
            else:
                continue
            names = "; ".join(control_verdict(each) for each in found) or "none"
            rows.append(f"| {label} | {data['python']} | {names} |")
    return rows


def r4_rows(
    gathered: dict[str, list[tuple[Dataset, Result]]], versions: Sequence[str]
) -> list[str]:
    """Write the R4 screening table: each benchmark's speedup on each interpreter.

    Args:
        gathered: `by_program`'s result.
        versions: The interpreters, in the table's column order.

    Returns:
        One row per benchmark, with its speedup on each interpreter, in bold when in R4.
    """
    rows = []
    for name, runs in sorted(gathered.items()):
        if not name.startswith("r4-"):
            continue
        cells = []
        for version in versions:
            result = next((r for d, r in runs if d["python"] == version), None)
            if result is None:
                cells.append("–")
                continue
            text = times(speedup(result["curves"].get(AS_WRITTEN, [])))
            cells.append(f"**{text}**" if in_r4(result) else text)
        rows.append(f"| `{name.removeprefix('r4-')}` | " + " | ".join(cells) + " |")
    return rows


def command_line(program: Program, mode: str) -> str:
    """Write the command that measures one of a program's curves, for the page.

    Args:
        program: The program.
        mode: Its mode.

    Returns:
        The ``stinter curve`` command, from the repository's root.
    """
    words = " ".join(
        word.replace("{mode}", mode).replace("{seconds}", "2").replace("{points}", "10000000")
        for word in program.words
    )
    return f"python -m stinter curve --rate '{RATE}' -- python bench/{program.script} {words}"


def render(datasets: Sequence[Dataset]) -> str:
    """Write the results page.

    Args:
        datasets: Every interpreter's data, in any order.

    Returns:
        The page, in Markdown.
    """
    ordered = sorted(datasets, key=lambda data: version_key(data["python"]), reverse=True)
    versions = [data["python"] for data in ordered]
    gathered = by_program(ordered)
    known = {program.name: program for program in PROGRAMS}
    titles = {name: program.title for name, program in known.items()} | {
        name: f"ftscalingbench `{name.removeprefix('r4-')}`"
        for name in gathered
        if name.startswith("r4-")
    }
    most = max((max(data["settings"]["threads"]) for data in ordered), default=16)
    lines = [
        "# Results",
        "",
        "Every number on this page was measured by `bench/hunt.py`, which rewrote the page "
        "from them; rerunning it replaces them all. Rates are millions of calls a second, all "
        "threads together; a speedup is the rate at the most threads over the rate at one. "
        "Charts have logarithmic axes, so a curve that scales perfectly runs along the "
        "dashed line.",
        "",
        *(where(data) for data in ordered),
        "",
        "To rerun it, on each interpreter in turn (an hour or two each):",
        "",
        "```bash",
        "python bench/hunt.py",
        "```",
        "",
        "## Summary",
        "",
        f"Each program at {most} threads, as written and with its fix: the rate, then the "
        "speedup over one thread.",
        "",
        "| Program | CPython | As written | Fixed | Findings |",
        "|---|---|---:|---:|---|",
        *summary_rows(gathered),
        "",
        *UNSEEN,
        "",
        "## Findings and what fixing them is worth",
        "",
        f"Every finding `stinter run` printed at {most} threads, with its share of the "
        "threads' CPU time (a lower bound) and the gain `stinter try --immortal` measured "
        f"at {most} threads. A finding that gains less than 10% counts as false "
        "(DESIGN.md §7.2).",
        "",
        "| Program | CPython | Object | Type | Share | Gain, immortal | Verdict |",
        "|---|---|---|---|---:|---:|---|",
        *(finding_rows(gathered, titles) or ["| none | | | | | | |"]),
        "",
        "## Controls",
        "",
        "Programs where the right answer is no finding (DESIGN.md §7.1): each fixed program, "
        "the local control, and the `ftscalingbench` benchmarks that scale. A finding there "
        "that `try` shows is worth 10% or more is real: the fix leaves that object shared "
        "(Jinja2's per-thread environments still escape through the one `Markup` class). Any "
        "other is a false finding.",
        "",
        "| Program | CPython | Findings |",
        "|---|---|---|",
        *control_rows(gathered, titles),
        "",
    ]
    for program in PROGRAMS:
        runs = gathered.get(program.name, [])
        if not runs:
            continue
        lines += [f"## {program.title}", "", program.about, ""]
        if program.fix:
            lines += [f"Fixed: {program.fix}.", ""]
        lines += ["```bash", command_line(program, program.before)]
        if program.after:
            lines.append(command_line(program, program.after))
        lines += ["```", ""]
        lines += charts(program.name, program.title, runs)
    lines += [
        "## R4: CPython's scaling benchmarks",
        "",
        f"`bench/r4_ftscaling.py` runs each of `ftscalingbench`'s benchmarks on the same "
        f"harness. A benchmark whose speedup at {most} threads is under {SCALES * most:g}x "
        "(in bold) is in R4, and hunted in like the programs above; the rest are controls.",
        "",
        "| Benchmark | " + " | ".join(f"CPython {version}" for version in versions) + " |",
        "|---|" + "---:|" * len(versions),
        *r4_rows(gathered, versions),
        "",
    ]
    for name, runs in sorted(gathered.items()):
        hunted = [
            (data, result) for data, result in runs if name.startswith("r4-") and in_r4(result)
        ]
        if hunted:
            lines += [f"### {titles[name]}", "", *charts(name, titles[name], hunted)]
    lines += [
        "## Earlier measurements",
        "",
        "[2026-12-04](2026-12-04.md): R1 before and after its fix, the first `try`, and what "
        "the sampler costs.",
        "",
    ]
    return "\n".join(lines)


def charts(name: str, title: str, runs: Sequence[tuple[Dataset, Result]]) -> list[str]:
    """Write a program's charts and problems for the page.

    Args:
        name: The program's name.
        title: Its title, for the charts' text.
        runs: Each interpreter's data and result for it.

    Returns:
        The lines: one image per interpreter, then any step that failed.
    """
    lines = [
        f"![{title} on CPython {data['python']}](svg/{chart_name(name, data['python'])})"
        for data, _ in runs
    ]
    lines.append("")
    for data, result in runs:
        if result["problem"]:
            lines += [f"On CPython {data['python']}: {result['problem']}", ""]
    return lines


# ----------------------------------------------------------------------- measuring


def argv(program: Program, mode: str, settings: Settings) -> list[str]:
    """Write a program's command line with ``{threads}`` left in it.

    Args:
        program: The program.
        mode: The mode to run.
        settings: The run's settings.

    Returns:
        This interpreter, the script, and its arguments.
    """
    filled = (
        word.replace("{mode}", mode)
        .replace("{seconds}", f"{settings.seconds:g}")
        .replace("{points}", str(settings.points))
        for word in program.words
    )
    return [sys.executable, str(BENCH / program.script), *filled]


def measure(command: Sequence[str], counts: Iterable[int], repeat: int) -> list[Point]:
    """Measure a curve.

    Args:
        command: The command, with ``{threads}`` in it.
        counts: The thread counts.
        repeat: Measured runs per point.

    Returns:
        The points, as `curve` measures them.
    """
    pattern = curve.compile_rate(RATE)
    points = []
    for threads in counts:
        point = curve.measure_point(command, threads, repeat, pattern)
        points.append(Point(threads=threads, rate=point.value, samples=list(point.samples)))
        print(f"    {threads:>3} threads  {rate(point.value)}", flush=True)
    return points


def profile(program: Program, mode: str, settings: Settings) -> list[Finding]:
    """Run ``stinter run`` on a program at the most threads and read its findings.

    Args:
        program: The program.
        mode: The mode to run.
        settings: The run's settings.

    Returns:
        The findings, costliest first, not yet tried.

    Raises:
        RuntimeError: If the run fails or saves no report.
    """
    most = max(settings.threads)
    command = curve.substitute(argv(program, mode, settings), most)
    with tempfile.TemporaryDirectory() as folder:
        out = Path(folder) / "report.json"
        result = subprocess.run(
            [sys.executable, "-m", "stinter", "run", "--out", str(out), "--", *command],
            capture_output=True,
            text=True,
            check=False,
        )
        if not out.exists():
            last = (result.stderr.strip().splitlines() or ["it printed nothing"])[-1]
            raise RuntimeError(
                f"`stinter run` saved no report (status {result.returncode}): {last}"
            )
        _, facts, judged = document.loads(out.read_text(encoding="utf-8"))
    return [
        Finding(
            name=found.holders[0].name if found.holders else found.type_name,
            type=found.type_name,
            share=findings.share(found, judged.baseline),
            target=target_of(found, program.script),
            immortal="",
            tried=[],
            problem=None,
        )
        for found in judged.findings
    ]


def attempt(program: Program, mode: str, finding: Finding, settings: Settings) -> Finding:
    """Measure what making a finding immortal is worth, with ``stinter try``.

    Args:
        program: The program it was found in.
        mode: The mode it was found in.
        finding: The finding, with a target.
        settings: The run's settings.

    Returns:
        The finding with ``try``'s rows, or with the reason it has none.
    """
    assert finding["target"] is not None
    counts = ",".join(str(count) for count in settings.threads)
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "stinter",
            "try",
            "--immortal",
            finding["target"],
            "--threads",
            counts,
            "--repeat",
            str(settings.repeat),
            "--rate",
            RATE,
            "--",
            *argv(program, mode, settings),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    tried = parse_tried(result.stdout)
    if result.returncode != 0 or not tried:
        last = (result.stderr.strip().splitlines() or [f"status {result.returncode}"])[-1]
        failed = finding.copy()
        failed["problem"] = last
        return failed
    for row in tried:
        print(
            f"    {row['threads']:>3} threads  {rate(row['before'])} -> {rate(row['immortal'])}",
            flush=True,
        )
    measured = finding.copy()
    measured["immortal"] = immortal_line(result.stdout)
    measured["tried"] = tried
    return measured


def tried_all(program: Program, mode: str, settings: Settings) -> list[Finding]:
    """Run ``stinter run`` on one mode, then ``stinter try`` on its costliest findings.

    Args:
        program: The program.
        mode: The mode.
        settings: The run's settings; ``tries`` caps the findings tried.

    Returns:
        Every finding, the first ``tries`` of those a module global holds measured.
    """
    found = profile(program, mode, settings)
    for index, finding in enumerate(found[: settings.tries]):
        if finding["target"] is not None:
            print(f"  stinter try --immortal {finding['target']}", flush=True)
            found[index] = attempt(program, mode, finding, settings)
    return found


def processor_load(command: str | None) -> float | None:
    """Read the processor load with the command ``--load`` gave.

    Args:
        command: A shell command that prints the load in percent, or None.

    Returns:
        The load, or None without a command or when it printed no number.
    """
    if command is None:
        return None
    result = subprocess.run(command, shell=True, capture_output=True, text=True, check=False)
    match = re.search(r"\d+(\.\d+)?", result.stdout)
    return float(match.group()) if match else None


def hunt(program: Program, settings: Settings, load: str | None) -> Result:
    """Run every step on one program.

    Args:
        program: The program.
        settings: The run's settings.
        load: The ``--load`` command, or None.

    Returns:
        What was measured; a failed step is named in ``problem`` and ends the program.
    """
    print(f"{program.title}", flush=True)
    result = Result(
        name=program.name,
        load=processor_load(load),
        curves={},
        findings=[],
        fixed_findings=None,
        problem=None,
    )
    counts = settings.threads
    try:
        print(f"  curve, {AS_WRITTEN}", flush=True)
        command = argv(program, program.before, settings)
        if program.group == R4:
            ends = (min(counts), max(counts))
            written = measure(command, ends, settings.repeat)
            result["curves"][AS_WRITTEN] = written
            if not in_r4(result):
                print("  scales: a control", flush=True)
                result["findings"] = tried_all(program, program.before, settings)
                return result
            middle = [count for count in counts if count not in ends]
            written = [written[0], *measure(command, middle, settings.repeat), written[1]]
            result["curves"][AS_WRITTEN] = written
        else:
            result["curves"][AS_WRITTEN] = measure(command, counts, settings.repeat)
        if program.after is not None:
            print(f"  curve, {FIXED}", flush=True)
            result["curves"][FIXED] = measure(
                argv(program, program.after, settings), counts, settings.repeat
            )
        print("  stinter run", flush=True)
        result["findings"] = tried_all(program, program.before, settings)
        if program.after is not None:
            print("  stinter run, fixed", flush=True)
            result["fixed_findings"] = tried_all(program, program.after, settings)
    except (curve.CurveError, RuntimeError, OSError) as problem:
        result["problem"] = f"stopped: {problem}"
        print(f"  {result['problem']}", flush=True)
    return result


def draw(name: str, title: str, data: Dataset, result: Result, path: Path) -> None:
    """Draw a program's curves on one interpreter as an SVG.

    The program as written, with its fix, and with its costliest tried finding immortal,
    against perfect scaling from its one-thread rate, on logarithmic axes.

    Args:
        name: The program's name.
        title: Its title.
        data: The interpreter's data.
        result: The program's result.
        path: Where to write the SVG.
    """
    import matplotlib  # here, so only drawing needs it

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.ticker import FuncFormatter, NullFormatter

    plt.rcParams.update(
        {
            "svg.hashsalt": name,
            "svg.fonttype": "none",
            "font.family": "sans-serif",
            "font.size": 10,
        }
    )
    ink, quiet, grid = "#191919", "#666666", "#e7e7e7"
    series: list[tuple[str, list[int], list[float], str]] = []
    written = result["curves"].get(AS_WRITTEN, [])
    if written:
        series.append(
            (AS_WRITTEN, [p["threads"] for p in written], [p["rate"] for p in written], "#257de0")
        )
    fixed = result["curves"].get(FIXED, [])
    if fixed:
        series.append(
            ("fixed", [p["threads"] for p in fixed], [p["rate"] for p in fixed], "#f47230")
        )
    tried = next((each for each in result["findings"] if each["tried"]), None)
    if tried is not None:
        series.append(
            (
                f"{tried['name']} immortal",
                [row["threads"] for row in tried["tried"]],
                [row["immortal"] for row in tried["tried"]],
                "#00b894",
            )
        )
    figure, axes = plt.subplots(figsize=(6.4, 4.0), dpi=100)
    figure.patch.set_facecolor("#ffffff")
    axes.set_facecolor("#ffffff")
    if written:
        start = written[0]
        counts = [p["threads"] for p in written]
        axes.plot(
            counts,
            [start["rate"] * count / start["threads"] for count in counts],
            linestyle=(0, (4, 3)),
            linewidth=1,
            color=quiet,
            label="perfect scaling",
        )
    for label, counts, rates, colour in series:
        axes.plot(counts, rates, linewidth=2, color=colour, marker="o", markersize=5, label=label)
    ends = sorted((rates[-1], counts[-1]) for _, counts, rates, _ in series)
    for (value, count), lift in zip(ends, label_lifts([value for value, _ in ends]), strict=True):
        axes.annotate(
            rate(value),
            (count, value),
            xytext=(7, lift),
            textcoords="offset points",
            va="center",
            color=ink,
            fontsize=9,
        )
    axes.set_xscale("log", base=2)
    axes.set_yscale("log")
    axes.yaxis.set_major_formatter(FuncFormatter(lambda value, _: f"{value:g}"))
    axes.yaxis.set_minor_formatter(NullFormatter())
    every = sorted({count for _, counts, _, _ in series for count in counts})
    axes.set_xticks(every, [str(count) for count in every])
    axes.set_xlabel("threads", color=quiet)
    axes.set_ylabel("million calls a second", color=quiet)
    axes.set_title(f"{title}, CPython {data['python']}", color=ink, loc="left", fontsize=11)
    axes.grid(True, which="major", color=grid, linewidth=0.8)
    axes.tick_params(colors=quiet, which="both")
    for side in ("top", "right"):
        axes.spines[side].set_visible(False)
    for side in ("left", "bottom"):
        axes.spines[side].set_color(grid)
    axes.legend(
        frameon=False,
        fontsize=9,
        labelcolor=ink,
        loc="upper center",
        bbox_to_anchor=(0.5, -0.2),
        ncol=len(series) + 1,
    )
    axes.margins(x=0.12)
    figure.tight_layout()
    path.parent.mkdir(parents=True, exist_ok=True)
    figure.savefig(path, format="svg", metadata={"Date": None})
    plt.close(figure)


def label_lifts(values: Sequence[float], apart: float = 1.25, step: float = 11.0) -> list[float]:
    """Space the labels at the curves' ends so that close values don't print over each other.

    Args:
        values: The values labelled, lowest first, on a logarithmic axis.
        apart: How many times bigger a value must be than the one below for its label to
            stay level with its point.
        step: How far, in points, a label too close to the one below is lifted.

    Returns:
        Each label's lift, in points.
    """
    lifts: list[float] = []
    for index, value in enumerate(values):
        close = index > 0 and values[index - 1] > 0 and value / values[index - 1] < apart
        lifts.append(lifts[-1] + step if close else 0.0)
    return lifts


def read(path: Path) -> Dataset | None:
    """Read a data file.

    Args:
        path: The file.

    Returns:
        Its data, or None when it doesn't exist or isn't one.
    """
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError, ValueError:
        return None
    return data if isinstance(data, dict) and data.get("format") == FORMAT else None  # type: ignore[return-value]


def rewrite(out: Path) -> None:
    """Draw every chart again and rewrite the page from every data file under ``out``.

    Args:
        out: The results folder.
    """
    datasets = [data for path in sorted((out / "data").glob("*.json")) if (data := read(path))]
    titles = {program.name: program.title for program in PROGRAMS}
    for data in datasets:
        for name, result in data["results"].items():
            if name in titles or (name.startswith("r4-") and in_r4(result)):
                title = titles.get(name, f"ftscalingbench {name.removeprefix('r4-')}")
                draw(name, title, data, result, out / "svg" / chart_name(name, data["python"]))
    (out / "README.md").write_text(render(datasets), encoding="utf-8")


def main(arguments: Sequence[str] | None = None) -> int:
    """Run the hunt.

    Args:
        arguments: The command line, without the program's name; None for ``sys.argv``.

    Returns:
        0 when every program ran through, 1 when a step failed on any.
    """
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--only", default="", metavar="NAMES", help="programs to run, by name")
    parser.add_argument(
        "--quick", action="store_true", help="check every step runs; measure nothing"
    )
    parser.add_argument("--out", default=str(BENCH / "results"), metavar="FOLDER")
    parser.add_argument("--load", metavar="COMMAND", help="a shell command printing the load in %%")
    parser.add_argument(
        "--redraw", action="store_true", help="only redraw the charts and the page from the data"
    )
    options = parser.parse_args(arguments)
    out = Path(options.out)
    if options.redraw:
        rewrite(out)
        return 0
    settings = QUICK if options.quick else Settings()
    every = (*PROGRAMS, *ftscaling())
    wanted = {name for name in options.only.split(",") if name}
    if wanted - {program.name for program in every} - {"r4"}:
        names = ", ".join(sorted(program.name for program in every))
        parser.error(f"--only takes these names, and r4 for all of R4: {names}")
    chosen = [
        program
        for program in every
        if not wanted or program.name in wanted or ("r4" in wanted and program.group == R4)
    ]
    commit = head_commit(BENCH.parent / ".git")
    results = {program.name: hunt(program, settings, options.load) for program in chosen}
    today = datetime.now().astimezone().date().isoformat()
    for result in results.values():
        result["commit"] = commit
        result["date"] = today
    version = platform.python_version()
    new = Dataset(
        format=FORMAT,
        python=version,
        system=f"{platform.system()} {platform.release()}",
        machine=platform.machine(),
        processor=processor_name(cpuinfo()),
        cpus=os.process_cpu_count() or 0,
        commit=commit,
        date=today,
        settings=Measured(
            threads=list(settings.threads),
            repeat=settings.repeat,
            seconds=settings.seconds,
            points=settings.points,
            tries=settings.tries,
        ),
        results=results,
    )
    path = out / "data" / f"cpython-{version}.json"
    merged = merge(read(path), new)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(merged, indent=1) + "\n", encoding="utf-8")
    rewrite(out)
    print(f"Wrote {path} and {out / 'README.md'}.")
    return 1 if any(result["problem"] for result in results.values()) else 0


def cpuinfo() -> str:
    """Read ``/proc/cpuinfo``.

    Returns:
        Its text, or empty where there is none.
    """
    try:
        return Path("/proc/cpuinfo").read_text(encoding="utf-8")
    except OSError:
        return ""


if __name__ == "__main__":
    sys.exit(main())
