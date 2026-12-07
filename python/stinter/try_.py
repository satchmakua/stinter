"""``stinter try --immortal``: what fixing one object would be worth, measured.

The command is run at each thread count twice: as it is, and with one object made
immortal just before the program starts its first thread (DESIGN.md §6.5). An immortal
object's reference count is never written, so the second run shows the program with
that contention gone. It is an experiment and never a fix: the object is never freed.

Both runs go through the same loader, ``python -m stinter.try_``, which runs the
program inside this interpreter the way `stinter run` does. The only difference between
the two columns is the immortal object.

Unless ``--only`` is given, the program is first profiled once, in this process, at the
largest thread count, to learn which objects are hot with the target: the ones the
report lists under it as "Also hot". They are made immortal with it.

The pure parts (reading a target, finding it among modules, the table) are separate
from the parts that start processes, so they can be tested with tables.
"""

import argparse
import ast
import contextlib
import io
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import PurePath
from types import ModuleType

from stinter import _boot, curve, findings, resolve
from stinter.interpreter import GIL_REFUSAL, current, refusal
from stinter.report import plural

LOADER = ("-m", "stinter.try_")
"""What follows the interpreter in the command that runs a program through `inside`."""

EXPERIMENT_ONLY = (
    "Experiment only: the object is never freed. "
    "The fixes listed in the report get the same effect safely."
)
"""What the table ends with (DESIGN.md §6.5)."""

OTHER_WAY = (
    "`try` reaches an object through a module global. To test a fix for an object no "
    "global holds, apply the fix and compare the two programs with `stinter curve`."
)
"""What to do when the object can't be named from a module (DESIGN.md §6.5)."""

IS_IMMORTAL: Callable[[object], bool] = getattr(sys, "_is_immortal", lambda _thing: False)
"""Says whether the interpreter already treats an object as immortal."""


class TryError(Exception):
    """Something the person running `try` has to fix, worded for them."""


class Unreachable(TryError):
    """The object ``--immortal`` names can't be found, or can't be made immortal."""


@dataclass(frozen=True, slots=True)
class Target:
    """The object ``--immortal`` names.

    Attributes:
        module: The module that holds it. The program's own file answers to its name
            without ``.py``, and to ``__main__``.
        name: The module global.
        attributes: The attributes to follow from that global, in order, and items,
            written as ``[1]`` or ``['key']``.
    """

    module: str
    name: str
    attributes: tuple[str, ...] = ()

    @property
    def label(self) -> str:
        """The object as the program writes it, such as ``SHARED`` or ``APP.cache``."""
        return self.name + "".join(field_label(part) for part in self.attributes)

    def __str__(self) -> str:
        return f"{self.module}:{self.label}"


@dataclass(frozen=True, slots=True)
class Hot:
    """What the profiling run said about the target.

    Attributes:
        finding: Whether the target was a finding.
        fields: The attributes of the target that hold the objects hot with it.
        unreachable: How many more objects were hot with it but aren't held as a plain
            attribute, so they can't be found again in another process.
    """

    finding: bool
    fields: tuple[str, ...] = ()
    unreachable: int = 0


def _path(expression: ast.expr) -> list[str] | None:
    """Read a chain of attributes and constant items down to a name.

    Args:
        expression: Such as the parse of ``REGISTRY['main'].cache``.

    Returns:
        The parts in order, such as ``["REGISTRY", "['main']", "cache"]``, or None when
        the expression is anything else.
    """
    if isinstance(expression, ast.Name):
        return [expression.id]
    if isinstance(expression, ast.Attribute):
        head = _path(expression.value)
        return None if head is None else [*head, expression.attr]
    if (
        isinstance(expression, ast.Subscript)
        and isinstance(expression.slice, ast.Constant)
        and type(expression.slice.value) in (int, str)
    ):
        head = _path(expression.value)
        return None if head is None else [*head, f"[{expression.slice.value!r}]"]
    return None


def parse_target(text: str) -> Target:
    """Read an ``--immortal`` value such as ``app:SHARED`` or ``app:CONFIG.cache``.

    Args:
        text: ``MODULE:NAME``, with ``.ATTRIBUTE`` or an item such as ``[0]`` or
            ``['key']`` added to reach further.

    Returns:
        The target.

    Raises:
        TryError: If the text doesn't have that shape.
    """
    module, colon, path = text.partition(":")
    try:
        parts = _path(ast.parse(path, mode="eval").body)
    except SyntaxError, ValueError:
        parts = None
    if not colon or parts is None or not all(part.isidentifier() for part in module.split(".")):
        raise TryError(
            "--immortal takes MODULE:NAME, such as app:SHARED, with .ATTRIBUTE or an item "
            f"such as [0] added to reach further; not {text!r}."
        )
    return Target(module=module, name=parts[0], attributes=tuple(parts[1:]))


def program_names(main: ModuleType) -> set[str]:
    """List the module names the program's own module answers to.

    Args:
        main: The program's ``__main__`` module.

    Returns:
        ``__main__``, the file's name without ``.py``, and for ``python -m`` the name
        it was run by.
    """
    names = {"__main__"}
    file = getattr(main, "__file__", None)
    if isinstance(file, str):
        names.add(PurePath(file).stem)
    name = getattr(getattr(main, "__spec__", None), "name", None)
    if isinstance(name, str):
        names.update({name, name.removesuffix(".__main__")})
    return names


def locate(target: Target, modules: Mapping[str, ModuleType]) -> object:
    """Find the object a target names.

    An attribute of a class is read from the class's own namespace, as the report named
    it: the descriptor, staticmethod or enum member itself, not what reading it through
    the class would give. Any other attribute is read as the program reads it, which can
    run the program's own code (a property, say); that is the program reading its own
    object, at the moment the experiment starts.

    Args:
        target: The target.
        modules: The loaded modules by name: ``sys.modules``.

    Returns:
        The object.

    Raises:
        Unreachable: If the module isn't loaded, has no such global, or an attribute
            can't be read.
    """
    main = modules.get("__main__")
    if main is not None and target.module in program_names(main):
        module: ModuleType | None = main
    else:
        module = modules.get(target.module)
    if module is None:
        raise Unreachable(f"The program didn't load a module named {target.module}.")
    names = vars(module)
    if target.name not in names:
        raise Unreachable(f"The module {target.module} has no global named {target.name}.")
    thing: object = names[target.name]
    reached = target.name
    for attribute in target.attributes:
        try:
            if attribute.startswith("["):
                thing = item(thing, attribute)
            else:
                thing = attribute_of(thing, attribute)
        except Exception as problem:  # whatever the program's own attribute access raises
            what = f"item {attribute}" if attribute.startswith("[") else f"attribute {attribute}"
            raise Unreachable(
                f"{target.module}:{reached} has no {what} that can be read."
            ) from problem
        reached = f"{reached}{field_label(attribute)}"
    return thing


def attribute_of(thing: object, attribute: str) -> object:
    """Read one attribute the way the report names it.

    Args:
        thing: The object reached so far.
        attribute: The attribute's name.

    Returns:
        For a class, the value in the first namespace of its method resolution order that
        has the name, untouched; otherwise ``getattr``'s answer.
    """
    if isinstance(thing, type):
        for kind in thing.__mro__:
            names = vars(kind)
            if attribute in names:
                return names[attribute]
    return getattr(thing, attribute)


def field_label(field: str) -> str:
    """Write a field the way it is read from its owner.

    Args:
        field: An attribute name, or an item such as ``[1]``.

    Returns:
        ``.name`` for an attribute, the item as it is for an item.
    """
    return field if field.startswith("[") else f".{field}"


def item(owner: object, field: str) -> object:
    """Read an item, such as ``[1]`` or ``['name']``, of a list, tuple or dict.

    Only the built-in containers are read, so none of the program's own code runs.

    Args:
        owner: The container.
        field: The item, as `resolve.item_of` writes it.

    Returns:
        The object at that index or key.

    Raises:
        LookupError: If `owner` isn't a list, tuple or dict, or has no such item.
    """
    try:
        key = ast.literal_eval(field[1:-1])
    except ValueError, SyntaxError:
        raise LookupError(field) from None
    if type(owner) not in (list, tuple, dict):
        raise LookupError(field)
    return owner[key]  # type: ignore[index]


def choose(
    target: Target,
    also: Sequence[str],
    modules: Mapping[str, ModuleType],
    is_immortal: Callable[[object], bool] = IS_IMMORTAL,
) -> list[tuple[str, object]]:
    """Pick the objects to make immortal: the target, then the named fields of it.

    Args:
        target: The target.
        also: Attributes of the target, or items such as ``[1]`` of a list, tuple or
            dict, whose objects go with it.
        modules: The loaded modules by name.
        is_immortal: Says whether an object is immortal already.

    Returns:
        Each object with the text that names it, the target first. An attribute that
        can't be read, or holds a string or an object that is immortal already, is
        left out.

    Raises:
        Unreachable: If the target can't be found, is a string, or is immortal already.
    """
    thing = locate(target, modules)
    if isinstance(thing, str):
        raise Unreachable(
            f"{target} is a str. Strings become immortal through sys.intern(): intern it "
            "in the program and compare the two programs with `stinter curve`."
        )
    if is_immortal(thing):
        raise Unreachable(f"{target} is immortal already, so there is nothing to try.")
    chosen = [(target.label, thing)]
    for field in also:
        try:
            held = item(thing, field) if field.startswith("[") else getattr(thing, field)
        except Exception:  # the field is gone or refuses: the target still goes ahead
            continue
        seen = any(held is other for _, other in chosen)
        if not (seen or isinstance(held, str) or is_immortal(held)):
            chosen.append((f"{target.label}{field_label(field)}", held))
    return chosen


def inside(argv: Sequence[str]) -> int:
    """Run a program in this interpreter, with objects made immortal if asked.

    This is what ``python -m stinter.try_`` runs, and `try` starts it for every
    measured run, with ``--immortal`` and without. The objects are made immortal just
    before the program starts its first thread.

    Args:
        argv: ``[--immortal MODULE:NAME] [--also ATTRIBUTE,...] -- command``.

    Returns:
        The program's exit status; 2 when the command can't be run inside this
        interpreter; 1 when the program ended well but nothing was made immortal, with
        the reason on standard error.
    """
    parser = argparse.ArgumentParser(
        prog="python -m stinter.try_",
        description="Run a program in this interpreter for `stinter try`.",
    )
    parser.add_argument("--immortal", metavar="MODULE:NAME")
    parser.add_argument("--also", default="", metavar="ATTRIBUTES")
    parser.add_argument("program", nargs=argparse.REMAINDER, metavar="command")
    arguments = parser.parse_args(argv)
    command = list(arguments.program)
    if command and command[0] == "--":
        command = command[1:]
    try:
        program = _boot.plan(command, sys.executable)
        target = parse_target(arguments.immortal) if arguments.immortal is not None else None
    except (_boot.CommandRefused, TryError) as refused:
        print(refused, file=sys.stderr)
        return 2
    if target is None:
        return _boot.execute(program)[0]

    also = [name for name in arguments.also.split(",") if name]
    made: list[str] = []
    problems: list[str] = []

    def make_immortal() -> None:
        try:
            for label, thing in choose(target, also, sys.modules):
                _boot.immortalize(thing)
                made.append(label)
        except (Unreachable, _boot.TapRefused) as problem:
            problems.append(str(problem))

    _boot.before_first_thread(make_immortal)
    status, _ = _boot.execute(program)
    if status != 0 or made:
        return status
    reason = problems[0] if problems else "The program never started a thread."
    print(f"Nothing was made immortal. {reason}", file=sys.stderr)
    return 1


def profile(program: _boot.Program, target: Target) -> Hot:
    """Run the program once under the sampler, in this process, and look for the target.

    The program's own output is not shown. When the sampler can't start here, the
    `TapRefused` from `_boot.start` comes through and the program has not been run;
    when the target isn't in the program, the `Unreachable` from `choose` does.

    Args:
        program: The program, at the thread count to profile it with.
        target: The object to look for among the findings.

    Returns:
        Whether the target was a finding, and which of its attributes hold the objects
        that were hot with it.

    Raises:
        TryError: If the program failed.
    """
    _boot.start()
    with contextlib.redirect_stdout(io.StringIO()):
        status, main = _boot.execute(program)
    _boot.stop()
    snapshot, resolution = resolve.finish(main, looks=False)
    if status != 0:
        raise TryError(f"The program exited with status {status} when profiled.")
    modules = {**sys.modules, "__main__": main}
    thing = choose(target, (), modules)[0][1]
    verdict = findings.judge(resolution.objects, resolution.unnamed, findings.baseline(snapshot))
    found = next((each for each in verdict.findings if each.address == id(thing)), None)
    if found is None:
        return Hot(finding=False)
    named = tuple(field.attribute for field in found.fields if field.attribute)
    return Hot(finding=True, fields=named, unreachable=len(found.fields) - len(named))


def immortal_line(
    target: Target, threads: int, hot: Hot | None, unprofiled: str | None = None
) -> str:
    """Say what the second column's runs make immortal, and how that was chosen.

    Args:
        target: The object ``--immortal`` names.
        threads: The thread count the program was profiled at.
        hot: What the profiling run found, or None when there wasn't one.
        unprofiled: Why there was no profiling run, when it wasn't the person's choice.

    Returns:
        One or two sentences, starting with ``Immortal:``.
    """
    label = target.label
    if hot is None:
        if unprofiled is None:
            return f"Immortal: {label} alone (--only)."
        return f"Immortal: {label} alone. Not profiled to see what is hot with it: {unprofiled}"
    profiled = f"when profiled at {plural(threads, 'thread')}"
    if not hot.finding:
        return f"Immortal: {label}. It was not a finding {profiled}, so little should change."
    if not hot.fields:
        text = f"Immortal: {label}, a finding {profiled}."
    else:
        fields = [field_label(name) for name in hot.fields]
        listed = fields[0] if len(fields) == 1 else f"{', '.join(fields[:-1])} and {fields[-1]}"
        text = f"Immortal: {label} and its {listed}, hot with it {profiled}."
    if hot.unreachable:
        more = plural(hot.unreachable, "more hot object")
        text += f" {more} under it can't be reached by attribute and stay as they are."
    return text


def gain(before: float, after: float, *, higher_is_better: bool) -> float:
    """Compare the run with the immortal object against the run without.

    Args:
        before: The program as it is: a rate, or seconds.
        after: The same with the object immortal.
        higher_is_better: True for rates, False for wall time.

    Returns:
        How many times better the immortal run is; below 1 means worse.
    """
    return after / before if higher_is_better else before / after


def header(label: str) -> str:
    """Format the table's first line.

    Args:
        label: The target as the program writes it.

    Returns:
        The column titles.
    """
    title = f"{label} immortal"
    return f"{'threads':>7}  {'before':>12}  {title:>12}  {'gain':>8}"


def row(threads: int, before: float, after: float, label: str, *, higher_is_better: bool) -> str:
    """Format one thread count as a table line.

    Args:
        threads: The thread count.
        before: The program as it is.
        after: The same with the object immortal.
        label: The target as the program writes it, which sets the third column's width.
        higher_is_better: True for rates, False for wall time.

    Returns:
        The count, both medians and the gain, aligned under `header`.
    """
    width = max(12, len(f"{label} immortal"))
    ratio = gain(before, after, higher_is_better=higher_is_better)
    return (
        f"{threads:>7}  {curve.format_value(before):>12}  "
        f"{curve.format_value(after):>{width}}  {ratio:>7.2f}x"
    )


def add_arguments(parser: argparse.ArgumentParser) -> None:
    """Add `try`'s options to its parser: its own, then the ones it shares with `curve`.

    Args:
        parser: The parser for the `try` command.
    """
    parser.add_argument(
        "--immortal",
        required=True,
        metavar="MODULE:NAME",
        help=(
            "the object to make immortal: a module global, such as app:SHARED, with "
            ".ATTRIBUTE added to reach further. The program's own file is named without .py"
        ),
    )
    parser.add_argument(
        "--only",
        action="store_true",
        help=(
            "make only that object immortal; without it, the program is profiled once "
            "and the objects hot with it are made immortal too"
        ),
    )
    curve.add_arguments(parser)


def measure(arguments: argparse.Namespace) -> None:
    """Measure both curves and print them, one row as each thread count finishes.

    A command that doesn't start this interpreter stops it with the `CommandRefused`
    from `_boot.plan`; a target that can't be read or found, or a profiling run that
    fails, with a `TryError`; a run that fails, with the `CurveError` from `curve`.

    Args:
        arguments: The parsed options from `add_arguments`.

    Raises:
        curve.CurveError: If ``--repeat`` is below one.
    """
    command: list[str] = arguments.program
    target = parse_target(arguments.immortal)
    counts = curve.parse_threads(arguments.threads)
    if arguments.repeat < 1:
        raise curve.CurveError("--repeat takes a whole number above zero.")
    pattern = curve.compile_rate(arguments.rate) if arguments.rate is not None else None
    most = max(counts)
    program = _boot.plan(curve.substitute(command, most), sys.executable)

    hot: Hot | None = None
    unprofiled: str | None = None
    if not arguments.only:
        try:
            hot = profile(program, target)
        except _boot.TapRefused as refused:
            unprofiled = str(refused)
    print(immortal_line(target, most, hot, unprofiled))
    print()

    also = ["--also", ",".join(hot.fields)] if hot is not None and hot.fields else []
    loader = [sys.executable, *LOADER]
    as_it_is = [*loader, "--", *command]
    immortal = [*loader, "--immortal", str(target), *also, "--", *command]
    higher_is_better = pattern is not None
    print(header(target.label), flush=True)
    for threads in counts:
        # The immortal runs go first: a target that can't be reached stops the
        # measurement at its first run, before any time goes into the other column.
        after = curve.measure_point(immortal, threads, arguments.repeat, pattern)
        before = curve.measure_point(as_it_is, threads, arguments.repeat, pattern)
        print(
            row(
                threads, before.value, after.value, target.label, higher_is_better=higher_is_better
            ),
            flush=True,
        )
    unit = (
        "Rates as the program printed them; gain is immortal over before."
        if higher_is_better
        else (
            "Seconds of wall time; gain is before over immortal. A program that runs for "
            "a set time and prints its rate needs --rate."
        )
    )
    print(unit)
    print(curve.footer(arguments.repeat))
    print(EXPERIMENT_ONLY)


def run(arguments: argparse.Namespace) -> int:
    """Run `stinter try`.

    Args:
        arguments: The parsed options from `add_arguments`.

    Returns:
        The process exit status: 0 when both curves were measured; 2 when the command
        can't be run inside this interpreter; 1 on an interpreter running with the GIL
        or when something else has to be fixed first. The reason goes to standard error.
    """
    if refusal(current()) == GIL_REFUSAL:
        print(GIL_REFUSAL, file=sys.stderr)
        return 1
    try:
        measure(arguments)
    except _boot.CommandRefused as refused:
        print(refused, file=sys.stderr)
        return 2
    except Unreachable as problem:
        print(f"{problem} {OTHER_WAY}", file=sys.stderr)
        return 1
    except (TryError, curve.CurveError) as problem:
        print(problem, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(inside(sys.argv[1:]))
