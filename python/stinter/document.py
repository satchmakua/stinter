"""The saved report, ``stinter.report/1``, and ``stinter report`` (DESIGN.md §6.2).

`stinter run --out FILE` saves what the run found as JSON; `stinter report FILE` reads
it back and prints the report the run printed. The document holds the values the text
is written from, so nothing is judged twice: an object that was a finding when the
program ran is a finding when the file is read, whatever the thresholds are by then.

`build` and `parse` are pure and each undoes the other. Beside the values `parse` reads,
`build` writes the figures worked out from them (the overlap, the cost ratio, the share
of CPU time, the fixes, the `try` command), so that a program reading the file doesn't
have to know how Stinter works them out. `parse` ignores those, and any key it doesn't
know: within ``/1`` fields are only added.
"""

import argparse
import json
import sys
from collections.abc import Mapping
from pathlib import Path

from stinter import findings, report
from stinter.findings import Baseline, Sampled, Thresholds, Verdict
from stinter.fixes import advise
from stinter.handoff import Handed
from stinter.report import RunFacts
from stinter.resolve import GLOBAL, Created, Field, Holder, Line, Resolved, Unnamed

FAMILY = "stinter.report/"
"""What the format name of every version starts with."""

FORMAT = FAMILY + "1"
"""The format this module writes and reads."""

BOUND = "bound"
"""An origin's ``how`` when it is the line that binds the global holding the object."""

HANDED = "handed"
"""An origin's ``how`` when it is the line that handed the object to threads, for an
object no module global holds (DESIGN.md §6.3)."""


class NotAReport(ValueError):
    """The text is not a ``stinter.report/1`` document. The message says what is wrong."""


def _line(line: Line, total: int) -> dict[str, object]:
    """Lay out one source line of an object.

    Args:
        line: The line.
        total: The object's sampled calls.

    Returns:
        The line's values, and its share of the object's samples.
    """
    return {
        "file": line.file,
        "line": line.line,
        "function": line.function,
        "text": line.text,
        "c_caller": line.caller,
        "threads": line.threads,
        "samples": line.samples,
        "share": line.samples / total if total else 0.0,
    }


def _measured(found: Sampled, baseline: Baseline) -> dict[str, object]:
    """Lay out what was sampled of an object, named or not.

    Args:
        found: The object.
        baseline: What its cost is measured against.

    Returns:
        The counts as the tap gave them, and the figures the thresholds read.
    """
    return {
        "threads": found.threads,
        "samples": found.samples,
        "windows": found.windows,
        "overlap_windows": found.overlap_windows,
        "overlap": findings.overlap(found),
        "cycles": found.cycles,
        "median_cycles": found.median_cycles,
        "cost_ratio": findings.cost_ratio(found, baseline),
        "estimated_ticks": findings.estimated_ticks(found, baseline),
        "cost_share": findings.share(found, baseline),
    }


def _named(
    found: Resolved, facts: RunFacts, baseline: Baseline, *, fought: bool
) -> dict[str, object]:
    """Lay out one object that has a name.

    Args:
        found: The object.
        facts: The run, for the `try` command.
        baseline: What its cost is measured against.
        fought: Whether it is a finding. Only a finding has fixes and a `try` command.

    Returns:
        The object as the document holds it.
    """
    first = found.holders[0] if found.holders else None
    origin = None
    if found.created is not None:
        origin = {"how": found.created.how, "file": found.created.file, "line": found.created.line}
    elif first is not None and first.file is not None and first.line is not None:
        origin = {"how": BOUND, "file": first.file, "line": first.line}
    elif found.handed:
        origin = {"how": HANDED, "file": found.handed[0].file, "line": found.handed[0].line}
    return {
        "address": hex(found.address),
        "type": found.type_name,
        "repr": found.look,
        "holders": [
            {
                "module": holder.module,
                "name": holder.name,
                "file": holder.file,
                "line": holder.line,
                "kind": holder.kind,
            }
            for holder in found.holders
        ],
        "origin": origin,
        "handed": [
            {"file": each.file, "line": each.line, "argument": each.argument, "text": each.text}
            for each in found.handed
        ],
        "role": found.role,
        "extension": found.extension,
        "created": None
        if found.created is None
        else {"file": found.created.file, "line": found.created.line, "how": found.created.how},
        **_measured(found, baseline),
        "lines": [_line(line, found.samples) for line in found.lines],
        "related": [
            {
                "attribute": field.attribute,
                "type": field.type_name,
                "repr": field.look,
                "samples": field.samples,
            }
            for field in found.fields
        ],
        "fixes": list(advise(found).ids) if fought else [],
        "try": report.try_command(found, facts.command, facts.interpreter) if fought else None,
    }


def _unnamed(entry: Unnamed, baseline: Baseline) -> dict[str, object]:
    """Lay out one address that has no object left to name.

    Args:
        entry: The address and what was sampled there.
        baseline: What its cost is measured against.

    Returns:
        The same keys a named object has, empty where only a live object could fill
        them in.
    """
    return {
        "address": hex(entry.address),
        "type": entry.type_name,
        "repr": None,
        "holders": [],
        "origin": None,
        "handed": [],
        "role": None,
        "extension": None,
        "created": None,
        **_measured(entry, baseline),
        "lines": [_line(line, entry.samples) for line in entry.lines],
        "related": [],
        "fixes": [],
        "try": None,
    }


def build(facts: RunFacts, verdict: Verdict) -> dict[str, object]:
    """Lay a run's report out as a ``stinter.report/1`` document.

    The sampling rate is written once, under ``run``: `facts.rate` and the baseline's
    are the same figure from the same snapshot.

    Args:
        facts: The run.
        verdict: Its findings and the rest.

    Returns:
        The document: the run facts, the calibration, the thresholds, and every object
        in the three groups the verdict sorts them into.
    """
    baseline = verdict.baseline
    thresholds = verdict.thresholds
    rate = baseline.ticks_per_second
    return {
        "format": FORMAT,
        "run": {
            "stinter": facts.version,
            "python": facts.python,
            "command": list(facts.command),
            "interpreter": facts.interpreter,
            "started": facts.started,
            "seconds": facts.seconds,
            "threads": facts.threads,
            "rate": facts.rate,
            "dropped": facts.dropped,
            "pinned_any": facts.pinned_any,
            "origins": facts.origins,
            "system": facts.system,
            "machine": facts.machine,
            "cpus": facts.cpus,
        },
        "calibration": {
            "uncontended_cycles": baseline.uncontended,
            "timer_cycles": baseline.timer,
            "cpu_ticks": baseline.cpu_ticks,
            "ticks_per_second": rate,
            "cpu_seconds": baseline.cpu_ticks / rate if rate > 0 else None,
        },
        "thresholds": {
            "min_samples": thresholds.min_samples,
            "min_threads": thresholds.min_threads,
            "min_overlap": thresholds.min_overlap,
            "min_cost_ratio": thresholds.min_cost_ratio,
            "min_share": thresholds.min_share,
        },
        "findings": [_named(found, facts, baseline, fought=True) for found in verdict.findings],
        "uncontended": [
            _named(found, facts, baseline, fought=False) for found in verdict.uncontended
        ],
        "short_lived": [_unnamed(entry, baseline) for entry in verdict.short_lived],
    }


def dumps(facts: RunFacts, verdict: Verdict) -> str:
    """Write a run's report as the text of a ``stinter.report/1`` file.

    Args:
        facts: The run.
        verdict: Its findings and the rest.

    Returns:
        The document as indented JSON, ending in a newline. ASCII only, so it reads
        the same whatever a later reader takes its encoding to be.
    """
    return json.dumps(build(facts, verdict), indent=2) + "\n"


class _Part:
    """One JSON object of a document, read key by key with each value checked.

    Every reader raises `NotAReport`, naming the key, when the key is missing or holds
    the wrong kind of value.

    Args:
        value: The JSON value, which should be an object.
        where: What to call it in a complaint, such as ``findings[0]``; empty for the
            document itself.

    Raises:
        NotAReport: The value is not a JSON object.
    """

    def __init__(self, value: object, where: str = "") -> None:
        if not isinstance(value, dict):
            raise NotAReport(f"{where or 'it'} should be a JSON object")
        self._values: Mapping[str, object] = value
        self._where = where

    def _path(self, key: str) -> str:
        """Name one of this object's keys in a complaint.

        Args:
            key: The key.

        Returns:
            The key after the object's own name, such as ``run.threads``.
        """
        return f"{self._where}.{key}" if self._where else key

    def has(self, key: str) -> bool:
        """Say whether a key is there.

        Args:
            key: The key.

        Returns:
            True when the object has the key, whatever it holds.
        """
        return key in self._values

    def present(self, key: str) -> bool:
        """Say whether a key is there and holds something.

        Args:
            key: The key.

        Returns:
            True when the object has the key and it isn't null.
        """
        return self._values.get(key) is not None

    def _get(self, key: str) -> object:
        """Read a key that has to be there.

        Args:
            key: The key.

        Returns:
            Its value.

        Raises:
            NotAReport: The key is missing.
        """
        if key not in self._values:
            raise NotAReport(f"{self._path(key)} is missing")
        return self._values[key]

    def text(self, key: str) -> str:
        """Read a string.

        Args:
            key: The key.

        Returns:
            The string.

        Raises:
            NotAReport: The key is missing or holds something else.
        """
        value = self._get(key)
        if not isinstance(value, str):
            raise NotAReport(f"{self._path(key)} should be a string")
        return value

    def text_or_none(self, key: str) -> str | None:
        """Read a string that may be null.

        Args:
            key: The key.

        Returns:
            The string, or None for null.
        """
        return None if self._get(key) is None else self.text(key)

    def whole(self, key: str) -> int:
        """Read a whole number.

        Args:
            key: The key.

        Returns:
            The number.

        Raises:
            NotAReport: The key is missing or holds something else, true and false
                included.
        """
        value = self._get(key)
        if isinstance(value, bool) or not isinstance(value, int):
            raise NotAReport(f"{self._path(key)} should be a whole number")
        return value

    def whole_or_none(self, key: str) -> int | None:
        """Read a whole number that may be null.

        Args:
            key: The key.

        Returns:
            The number, or None for null.
        """
        return None if self._get(key) is None else self.whole(key)

    def number(self, key: str) -> float:
        """Read a number, whole or not.

        Args:
            key: The key.

        Returns:
            The number as a float.

        Raises:
            NotAReport: The key is missing or holds something else, true and false
                included.
        """
        value = self._get(key)
        if isinstance(value, bool) or not isinstance(value, int | float):
            raise NotAReport(f"{self._path(key)} should be a number")
        return float(value)

    def ticks(self, key: str) -> float:
        """Read a calibrated number of ticks as it was written.

        Args:
            key: The key.

        Returns:
            The number: whole where the run took a median and a fraction where it took
            a mean. A whole number stays one, so the report writes out as it was read.

        Raises:
            NotAReport: The key is missing or holds something else, true and false
                included.
        """
        value = self._get(key)
        if isinstance(value, bool) or not isinstance(value, int | float):
            raise NotAReport(f"{self._path(key)} should be a number")
        return value

    def flag(self, key: str) -> bool:
        """Read true or false.

        Args:
            key: The key.

        Returns:
            The value.

        Raises:
            NotAReport: The key is missing or holds something else.
        """
        value = self._get(key)
        if not isinstance(value, bool):
            raise NotAReport(f"{self._path(key)} should be true or false")
        return value

    def address(self, key: str) -> int:
        """Read an address, which the document writes in hexadecimal.

        Args:
            key: The key.

        Returns:
            The address.

        Raises:
            NotAReport: The key is missing or doesn't hold a string such as ``0x7f00``.
        """
        text = self.text(key)
        try:
            return int(text, 16)
        except ValueError:
            raise NotAReport(f"{self._path(key)} should be an address such as 0x7f00") from None

    def items(self, key: str) -> list[object]:
        """Read a list.

        Args:
            key: The key.

        Returns:
            The list's items, unchecked.

        Raises:
            NotAReport: The key is missing or holds something else.
        """
        value = self._get(key)
        if not isinstance(value, list):
            raise NotAReport(f"{self._path(key)} should be a list")
        return value

    def texts(self, key: str) -> tuple[str, ...]:
        """Read a list of strings.

        Args:
            key: The key.

        Returns:
            The strings.

        Raises:
            NotAReport: The key is missing, or holds anything but a list of strings.
        """
        items = self.items(key)
        if not all(isinstance(item, str) for item in items):
            raise NotAReport(f"{self._path(key)} should be a list of strings")
        return tuple(str(item) for item in items)

    def part(self, key: str) -> _Part:
        """Read an object.

        Args:
            key: The key.

        Returns:
            The object, ready to be read the same way.
        """
        return _Part(self._get(key), self._path(key))

    def parts(self, key: str) -> list[_Part]:
        """Read a list of objects.

        Args:
            key: The key.

        Returns:
            The objects, each ready to be read the same way.
        """
        return [
            _Part(item, f"{self._path(key)}[{index}]") for index, item in enumerate(self.items(key))
        ]


def _lines(part: _Part) -> tuple[Line, ...]:
    """Read an object's source lines.

    Args:
        part: The object.

    Returns:
        The lines, in the document's order.
    """
    return tuple(
        Line(
            file=line.text("file"),
            line=line.whole("line"),
            function=line.text("function"),
            text=line.text_or_none("text"),
            caller=line.text_or_none("c_caller"),
            samples=line.whole("samples"),
            threads=line.whole("threads"),
        )
        for line in part.parts("lines")
    )


def _resolved(part: _Part) -> Resolved:
    """Read one object that has a name.

    Args:
        part: The object.

    Returns:
        The object as the report module takes it.
    """
    return Resolved(
        address=part.address("address"),
        type_name=part.text("type"),
        look=part.text_or_none("repr"),
        holders=tuple(
            Holder(
                module=holder.text("module"),
                name=holder.text("name"),
                file=holder.text_or_none("file"),
                line=holder.whole_or_none("line"),
                kind=holder.text("kind") if holder.has("kind") else GLOBAL,
            )
            for holder in part.parts("holders")
        ),
        fields=tuple(
            Field(
                attribute=field.text_or_none("attribute"),
                type_name=field.text("type"),
                look=field.text_or_none("repr"),
                samples=field.whole("samples"),
            )
            for field in part.parts("related")
        ),
        lines=_lines(part),
        samples=part.whole("samples"),
        threads=part.whole("threads"),
        windows=part.whole("windows"),
        overlap_windows=part.whole("overlap_windows"),
        cycles=part.whole("cycles"),
        median_cycles=part.whole("median_cycles"),
        handed=tuple(
            Handed(
                file=each.text("file"),
                line=each.whole("line"),
                argument=each.text_or_none("argument"),
                text=each.text_or_none("text"),
            )
            for each in (part.parts("handed") if part.has("handed") else [])
        ),
        created=_created(part),
        role=part.text_or_none("role") if part.has("role") else None,
        extension=part.text_or_none("extension") if part.has("extension") else None,
    )


def _created(part: _Part) -> Created | None:
    """Read where an object was created, from a document that may predate the key.

    Args:
        part: The object.

    Returns:
        Where it was created, or None.
    """
    if not part.present("created"):
        return None
    created = part.part("created")
    return Created(file=created.text("file"), line=created.whole("line"), how=created.text("how"))


def _short_lived(part: _Part) -> Unnamed:
    """Read one address that has no object left to name.

    Args:
        part: The object.

    Returns:
        The address as the report module takes it.
    """
    return Unnamed(
        address=part.address("address"),
        type_name=part.text_or_none("type"),
        lines=_lines(part),
        samples=part.whole("samples"),
        threads=part.whole("threads"),
        windows=part.whole("windows"),
        overlap_windows=part.whole("overlap_windows"),
        cycles=part.whole("cycles"),
        median_cycles=part.whole("median_cycles"),
    )


def parse(document: object) -> tuple[RunFacts, Verdict]:
    """Read a ``stinter.report/1`` document back into what the report is written from.

    Args:
        document: The parsed JSON.

    Returns:
        The run, and its findings and the rest, as `build` was given them.

    Raises:
        NotAReport: The document is some other JSON, a report in a later format, or a
            report with a value missing or of the wrong kind.
    """
    whole = _Part(document)
    name = whole.text("format") if whole.has("format") else None
    if name != FORMAT:
        if name is not None and name.startswith(FAMILY):
            raise NotAReport(
                f"it is a {name} report, written by a newer Stinter; this one reads {FORMAT}"
            )
        raise NotAReport(f'it has no "format": "{FORMAT}"')
    run = whole.part("run")
    calibration = whole.part("calibration")
    bars = whole.part("thresholds")
    facts = RunFacts(
        version=run.text("stinter"),
        python=run.text("python"),
        threads=run.whole("threads"),
        seconds=run.number("seconds"),
        rate=run.whole("rate"),
        dropped=run.whole("dropped"),
        pinned_any=run.flag("pinned_any"),
        origins=run.flag("origins") if run.has("origins") else False,
        command=run.texts("command"),
        interpreter=run.text("interpreter"),
        system=run.text("system"),
        machine=run.text("machine"),
        cpus=run.whole("cpus"),
        started=run.text("started"),
    )
    verdict = Verdict(
        findings=tuple(_resolved(part) for part in whole.parts("findings")),
        uncontended=tuple(_resolved(part) for part in whole.parts("uncontended")),
        short_lived=tuple(_short_lived(part) for part in whole.parts("short_lived")),
        thresholds=Thresholds(
            min_samples=bars.whole("min_samples"),
            min_threads=bars.whole("min_threads"),
            min_overlap=bars.number("min_overlap"),
            min_cost_ratio=bars.number("min_cost_ratio"),
            min_share=bars.number("min_share"),
        ),
        baseline=Baseline(
            uncontended=calibration.ticks("uncontended_cycles"),
            timer=calibration.ticks("timer_cycles"),
            cpu_ticks=calibration.number("cpu_ticks"),
            rate=facts.rate,
            ticks_per_second=calibration.number("ticks_per_second"),
        ),
    )
    return facts, verdict


def loads(text: str) -> tuple[object, RunFacts, Verdict]:
    """Read the text of a saved report.

    Args:
        text: What the file holds.

    Returns:
        The document as it was written, unknown keys and all, then the run and its
        findings and the rest.

    Raises:
        NotAReport: The text is not JSON, or not a ``stinter.report/1`` document.
    """
    try:
        document = json.loads(text)
    except ValueError as problem:
        raise NotAReport(f"it is not JSON ({problem})") from None
    return (document, *parse(document))


def save(path: str, facts: RunFacts, verdict: Verdict) -> None:
    """Write a run's report to a file.

    Args:
        path: The file to write. One that is there already is replaced.
        facts: The run.
        verdict: Its findings and the rest.
    """
    Path(path).write_text(dumps(facts, verdict), encoding="utf-8")


def add_arguments(parser: argparse.ArgumentParser) -> None:
    """Add `report`'s file and options to a parser.

    Args:
        parser: The `report` command's parser.
    """
    parser.add_argument("file", metavar="FILE", help="a report saved by `run --out FILE`")
    parser.add_argument(
        "--all",
        action="store_true",
        dest="everything",
        help="also list the objects that were shared but uncontended, and the ones that "
        "were gone before they could be named",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="print the report as JSON, not as text: the whole document, whatever --all says",
    )


def run(arguments: argparse.Namespace) -> int:
    """Print a saved report again.

    Args:
        arguments: The parsed command line: `file`, `everything`, `json`.

    Returns:
        0, or 1 when the file can't be read or is not a report this Stinter reads.
    """
    try:
        text = Path(arguments.file).read_text(encoding="utf-8")
    except OSError as problem:
        print(f"Can't read {arguments.file}: {problem.strerror or problem}.", file=sys.stderr)
        return 1
    except UnicodeDecodeError:
        print(f"{arguments.file} is not a Stinter report: it is not text.", file=sys.stderr)
        return 1
    try:
        document, facts, verdict = loads(text)
    except NotAReport as problem:
        print(f"{arguments.file} is not a Stinter report: {problem}.", file=sys.stderr)
        return 1
    if arguments.json:
        print(json.dumps(document, indent=2))
    else:
        print(report.render(facts, verdict, everything=arguments.everything))
    return 0
