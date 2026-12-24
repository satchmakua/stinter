"""The report's wording, pinned (DESIGN.md §6.2)."""

from dataclasses import replace

import pytest

from stinter import findings, report
from stinter.handoff import Handed
from stinter.resolve import Created, Field, Holder, Line, Resolved, Unnamed

FACTS = report.RunFacts(
    version="0.1", python="3.15.2", threads=16, seconds=12.44, rate=64, dropped=0
)
PARTIAL = Resolved(
    address=0x1000,
    type_name="functools.partial",
    look="functools.partial(<function f>, 1)",
    holders=(Holder(module="__main__", name="SHARED", file="/work/partial_toy.py", line=19),),
    fields=(
        Field(attribute="args", type_name="tuple", look="(1,)", samples=1700),
        Field(attribute="func", type_name="function", look="<function f>", samples=1700),
        Field(attribute="keywords", type_name="dict", look="{}", samples=1600),
    ),
    lines=(
        Line(
            file="/work/partial_toy.py",
            line=30,
            function="worker",
            text="fn(2)",
            caller="partial_vectorcall",
            samples=5000,
            threads=16,
        ),
    ),
    samples=5000,
    threads=16,
    windows=100,
    overlap_windows=99,
    cycles=2_000_000,
    median_cycles=412,
)
# The timer's 16 ticks off each of 5,000 samples, at 1 in 64: a quarter of this CPU time.
BASELINE = findings.Baseline(uncontended=21, timer=16, cpu_ticks=491_520_000, rate=64)

ONE_FINDING = """\
Stinter 0.1 · python 3.15.2 free-threaded · 16 threads · 12.4 s · 1 in 64 shared decrements sampled

Finding 1 of 1: reference-count contention
  Object      functools.partial  functools.partial(<function f>, 1)
  Held by     the global SHARED in partial_toy.py, set at line 19
  Shared by   16 threads, two or more of them at once in 99% of 10 ms windows
  Cost        at least 25% of the threads' CPU time goes to dropping references to it
              (400 ticks per drop on average; 21 when uncontended on this machine)
  Touched at  partial_toy.py:30   fn(2)   16 threads   100% of samples   inside C: partial_vectorcall
  Also hot    its .args (tuple (1,)), .func (function f), .keywords (dict {}): same lines

  Why   Threads that don't own them take and drop references to this object's fields at
        the line above, so all 16 threads write the same counters.
  Fix   Give each thread its own: create the functools.partial inside the thread
        function, or pass a fresh one to each thread.
  Or    Keep one, and hand each thread a ft_utils.local.LocalWrapper(SHARED).
  Note  The references are taken inside C (partial_vectorcall), not by your Python code.
        If that function is CPython's and a copy per thread isn't possible, this is
        worth reporting to CPython.

Nothing else passed the thresholds. Samples dropped: 0. Thresholds: 200 samples, 2
threads, 20% overlap, 1.5x uncontended cost, 1% of CPU time. Some builds of Python drop
part of their shared references where Stinter can't see them; `python -m stinter doctor`
checks this one."""

NOTHING = """\
Stinter 0.1 · python 3.15.2 free-threaded · 16 threads · 12.4 s · 1 in 64 shared decrements sampled

No reference-count contention found. If the program still doesn't scale, look at lock
waits (samply shows time in `_PyMutex_LockTimed` and `_PyCriticalSection_BeginSlow`) and
at work that isn't parallel. Samples dropped: 0. Thresholds: 200 samples, 2 threads, 20%
overlap, 1.5x uncontended cost, 1% of CPU time. Some builds of Python drop part of their
shared references where Stinter can't see them; `python -m stinter doctor` checks this
one."""


def test_one_finding_reads_as_the_design_has_it() -> None:
    verdict = findings.judge([PARTIAL], [], BASELINE)
    assert report.render(FACTS, verdict) == ONE_FINDING


def test_nothing_found_says_so_plainly() -> None:
    assert report.render(FACTS, findings.judge([], [], BASELINE)) == NOTHING
    assert report.NOTHING_FOUND.startswith("No reference-count contention found. If the program")


CALM = replace(PARTIAL, address=2, overlap_windows=0)
BRIEF = Unnamed(
    address=0x2000,
    type_name="dict",
    lines=(replace(PARTIAL.lines[0], file="/work/server.py", line=41, samples=400, threads=4),),
    samples=400,
    threads=4,
    windows=10,
    overlap_windows=9,
    cycles=320_000,
    median_cycles=400,
)


def test_the_closing_counts_what_all_would_list() -> None:
    alone = replace(PARTIAL, address=3, threads=1)
    # One thread's own object is named when it outlives the run, and is not counted.
    verdict = findings.judge([PARTIAL, CALM, alone], [BRIEF], BASELINE)
    assert report.closing(verdict, dropped=1234) == (
        "Nothing else passed the thresholds. 1 shared but uncontended object and 1 short-lived\n"
        "object are listed with --all. Samples dropped: 1,234. Thresholds: 200 samples, 2\n"
        "threads, 20% overlap, 1.5x uncontended cost, 1% of CPU time. Some builds of Python drop\n"
        "part of their shared references where Stinter can't see them; `python -m stinter doctor`\n"
        "checks this one."
    )
    # A report that lists them says so, and doesn't send the reader to an option.
    listed = " ".join(report.closing(verdict, dropped=0, everything=True).split())
    assert "1 shared but uncontended object and 1 short-lived object are listed above." in listed
    assert "--all" not in listed


@pytest.mark.parametrize(
    ("named", "unnamed", "sentence"),
    [
        ([PARTIAL, CALM], [], "1 shared but uncontended object is listed with --all."),
        ([PARTIAL, CALM, replace(CALM, address=4)], [], "2 shared but uncontended objects are"),
        ([PARTIAL], [BRIEF], "1 short-lived object is listed with --all."),
        # With no finding the closing still says what was shared: that is when a reader
        # most wants to look.
        ([CALM], [], "isn't parallel. 1 shared but uncontended object is listed with --all."),
    ],
)
def test_the_closing_counts_only_what_there_is(
    named: list[Resolved], unnamed: list[Unnamed], sentence: str
) -> None:
    text = " ".join(report.closing(findings.judge(named, unnamed, BASELINE), dropped=0).split())
    assert sentence in text
    # A group with nothing in it is left out, not counted as 0.
    assert " 0 shared" not in text
    assert " 0 short-lived" not in text


def test_nothing_to_list_is_not_mentioned() -> None:
    for named in ([PARTIAL], []):
        text = report.closing(findings.judge(named, [], BASELINE), dropped=0)
        assert "listed" not in text


EVERYTHING = """\
Shared but uncontended 1 of 1
  Object      functools.partial  functools.partial(<function f>, 1)
  Held by     the global SHARED in partial_toy.py, set at line 19
  Shared by   16 threads, two or more of them at once in 0% of 10 ms windows
  Cost        at least 25% of the threads' CPU time goes to dropping references to it
              (400 ticks per drop on average; 21 when uncontended on this machine)
  Touched at  partial_toy.py:30   fn(2)   16 threads   100% of samples   inside C: partial_vectorcall
  Also hot    its .args (tuple (1,)), .func (function f), .keywords (dict {}): same lines
  Short of    20% overlap

Short-lived 1 of 1
  Object      dict, gone before the program ended
  Shared by   4 threads, two or more of them at once in 90% of 10 ms windows
  Cost        at least 4% of the threads' CPU time goes to dropping references to it
              (800 ticks per drop on average; 21 when uncontended on this machine)
  Touched at  server.py:41   fn(2)   4 threads   100% of samples   inside C: partial_vectorcall

Nothing else passed the thresholds. 1 shared but uncontended object and 1 short-lived
object are listed above. Samples dropped: 0. Thresholds: 200 samples, 2 threads, 20%
overlap, 1.5x uncontended cost, 1% of CPU time. Some builds of Python drop part of their
shared references where Stinter can't see them; `python -m stinter doctor` checks this
one."""


def test_all_lists_the_rest_after_the_findings() -> None:
    verdict = findings.judge([PARTIAL, CALM], [BRIEF], BASELINE)
    plain = report.render(FACTS, verdict)
    everything = report.render(FACTS, verdict, everything=True)
    findings_part = ONE_FINDING[: ONE_FINDING.index("Nothing else passed")]
    assert plain.startswith(findings_part)
    assert "Shared but uncontended 1" not in plain
    assert everything == findings_part + EVERYTHING


def test_all_adds_nothing_when_there_is_nothing_more() -> None:
    verdict = findings.judge([PARTIAL], [], BASELINE)
    assert report.render(FACTS, verdict, everything=True) == ONE_FINDING


@pytest.mark.parametrize(
    ("found", "missed"),
    [
        (CALM, "20% overlap"),
        (replace(PARTIAL, cycles=157_000), "1.5x uncontended cost"),
        (replace(PARTIAL, samples=1000, cycles=92_000), "1% of CPU time"),
        (
            replace(PARTIAL, overlap_windows=0, cycles=100_000),
            "20% overlap, 1.5x uncontended cost, 1% of CPU time",
        ),
    ],
)
def test_a_shared_object_says_which_thresholds_it_fell_short_of(
    found: Resolved, missed: str
) -> None:
    assert report.short_of(found, BASELINE, findings.DEFAULT) == missed
    lines = report.uncontended(found, 2, 7, BASELINE, findings.DEFAULT)
    assert lines[0] == "Shared but uncontended 2 of 7"
    assert lines[-1] == f"  Short of    {missed}"
    # Nothing to fix, so no advice and no experiment.
    assert not any(line.lstrip().startswith(("Why", "Fix", "Or ", "Test")) for line in lines)


def test_a_short_lived_object_with_no_type_left_says_so() -> None:
    gone = replace(BRIEF, type_name=None, lines=())
    assert report.short_lived(gone, 1, 3, BASELINE)[:2] == [
        "Short-lived 1 of 3",
        "  Object      type not known, gone before the program ended",
    ]


def test_objects_that_were_never_pinned_are_not_called_nothing() -> None:
    brief = BRIEF
    gone = Unnamed(
        address=0x4000,
        type_name=None,
        lines=(),
        samples=300,
        threads=4,
        windows=10,
        overlap_windows=9,
        cycles=160_000,
        median_cycles=400,
    )
    text = " ".join(report.closing(findings.judge([], [brief, gone], BASELINE), dropped=0).split())
    assert text.startswith(
        "No finding has a name: 2 objects passed the thresholds but didn't outlive the run, "
        "so nothing was left to name. The busiest is a dict, touched at server.py:41. "
        "--pin keeps such objects alive to be named, and can change how the program runs. "
        "2 short-lived objects are listed with --all. Samples dropped: 0."
    )
    assert "No reference-count contention found" not in text

    text = report.closing(findings.judge([], [gone], BASELINE), dropped=0)
    assert "1 object passed" in text
    assert "The busiest is a object of a type that is gone too." in text

    # With every hot object pinned, what is still nameless died before its pin.
    verdict = findings.judge([], [brief], BASELINE)
    text = " ".join(report.closing(verdict, dropped=0, pinned_any=True).split())
    assert text.startswith(
        "No finding has a name: 1 object passed the thresholds but died too soon to be "
        "pinned. The busiest is a dict, touched at server.py:41. "
        "1 short-lived object is listed with --all. " + report.PINNED_ANY
    )
    assert "--pin keeps" not in text


def test_a_report_made_with_every_hot_object_pinned_says_so() -> None:
    verdict = findings.judge([PARTIAL], [], BASELINE)
    plain = report.render(FACTS, verdict)
    pinned = report.render(replace(FACTS, pinned_any=True), verdict)
    assert report.PINNED_ANY not in " ".join(plain.split())
    assert (
        "Nothing else passed the thresholds. Hot objects were pinned (--pin), which can "
        "change how the program runs. Samples dropped: 0."
    ) in " ".join(pinned.split())


def test_two_findings_are_numbered_and_separated() -> None:
    second = replace(PARTIAL, address=2, cycles=1_000_000, holders=(), fields=(), look=None)
    text = report.render(FACTS, findings.judge([second, PARTIAL], [], BASELINE))
    assert "Finding 1 of 2: reference-count contention\n  Object      functools.partial  f" in text
    assert (
        "\n\nFinding 2 of 2: reference-count contention\n  Object      functools.partial\n" in text
    )
    assert "  Held by     no module global\n" in text
    assert text.count("Also hot") == 1


@pytest.mark.parametrize(
    ("holders", "text"),
    [
        ((), "no module global"),
        (
            (Holder(module="settings", name="CACHE", file=None, line=None),),
            "the global CACHE in the module settings",
        ),
        (
            (
                Holder(module="__main__", name="A", file="/x/app.py", line=3),
                Holder(module="lib", name="B", file="/x/lib.py", line=9),
                Holder(module="lib2", name="C", file=None, line=None),
            ),
            "the global A in app.py, set at line 3 (and 2 other globals)",
        ),
        (
            (
                Holder(
                    module="__main__",
                    name="Config.CACHE",
                    file="/x/app.py",
                    line=7,
                    kind="class attribute",
                ),
            ),
            "the class attribute Config.CACHE in app.py, set at line 7",
        ),
        (
            (
                Holder("__main__", "SHARED.table", "/x/app.py", 12, kind="attribute"),
                Holder("__main__", "OTHER.table", "/x/app.py", 13, kind="attribute"),
            ),
            "the attribute SHARED.table in app.py (SHARED is set at line 12) (and 1 other name)",
        ),
        (
            (Holder("lib", "SHARED.table", None, None, kind="attribute"),),
            "the attribute SHARED.table in the module lib",
        ),
        (
            (Holder("__main__", "REGISTRY['main']", "/x/app.py", 4, kind="item"),),
            "the item REGISTRY['main'] in app.py (REGISTRY is set at line 4)",
        ),
    ],
)
def test_held_by(holders: tuple[Holder, ...], text: str) -> None:
    assert report.held_by(holders) == text


@pytest.mark.parametrize(
    ("field", "text"),
    [
        (Field(attribute="args", type_name="tuple", look="(1,)", samples=1), ".args (tuple (1,))"),
        (
            Field(attribute="func", type_name="function", look="<function f>", samples=1),
            ".func (function f)",
        ),
        (
            Field(attribute="cache", type_name="app.Service", look=None, samples=1),
            ".cache (app.Service)",
        ),
        (Field(attribute=None, type_name="dict", look="{}", samples=1), "a field (dict {})"),
        (Field(attribute="[1]", type_name="float", look="0.5", samples=1), "[1] (float 0.5)"),
    ],
)
def test_field_text(field: Field, text: str) -> None:
    assert report.field_text(field) == text


@pytest.mark.parametrize(
    ("caller", "text", "ending"),
    [
        (
            "partial_vectorcall",
            "fn(2)",
            "fn(2)   3 threads   25% of samples   inside C: partial_vectorcall",
        ),
        (
            "_TAIL_CALL_COMPARE_OP",
            "a == b",
            "a == b   3 threads   25% of samples   bytecode: COMPARE_OP",
        ),
        ("_PyEval_EvalFrameDefault", "a == b", "a == b   3 threads   25% of samples"),
        (None, None, "app.py:7   3 threads   25% of samples"),
    ],
)
def test_line_text(caller: str | None, text: str | None, ending: str) -> None:
    line = Line(
        file="/x/app.py", line=7, function="work", text=text, caller=caller, samples=50, threads=3
    )
    written = report.line_text(line, total=200)
    assert written.startswith("app.py:7   ")
    assert written.endswith(ending)


def test_minor_lines_are_left_out_and_the_rest_capped() -> None:
    base = PARTIAL.lines[0]
    many = tuple(replace(base, line=number, samples=600) for number in range(1, 8))
    rare = replace(base, line=99, samples=10)
    found = replace(PARTIAL, lines=(*many, rare), samples=4210)
    lines = report.finding(found, 1, 1, BASELINE)
    listed = [line for line in lines if "partial_toy.py:" in line]
    assert len(listed) == report.MAX_LINES
    assert listed[0].startswith("  Touched at  partial_toy.py:1   ")
    assert listed[1].startswith("              partial_toy.py:2   ")
    assert not any("partial_toy.py:99" in line for line in lines)


def test_plural() -> None:
    assert report.plural(1, "thread") == "1 thread"
    assert report.plural(16, "thread") == "16 threads"
    assert report.plural(0, "sample") == "0 samples"
    assert report.plural(12345, "sample") == "12,345 samples"


RAN = ("python3.15t", "partial_toy.py", "shared", "2", "16")


def test_a_finding_held_by_a_global_ends_with_the_command_that_tests_it() -> None:
    facts = replace(FACTS, command=RAN, interpreter="python3.15t")
    text = report.render(facts, findings.judge([PARTIAL], [], BASELINE))
    lines = ONE_FINDING.splitlines()
    note_ends = lines.index("        worth reporting to CPython.")
    lines.insert(
        note_ends + 1,
        "  Test  python3.15t -m stinter try --immortal partial_toy:SHARED "
        "-- python3.15t partial_toy.py shared 2 {threads}",
    )
    assert text.splitlines() == lines


@pytest.mark.parametrize(
    ("holder", "command", "text"),
    [
        # The program's own file is named without .py.
        (
            Holder(module="__main__", name="SHARED", file="/work/partial_toy.py", line=19),
            RAN,
            "python -m stinter try --immortal partial_toy:SHARED "
            "-- python3.15t partial_toy.py shared 2 {threads}",
        ),
        # A global of an imported module goes by the module's name.
        (
            Holder(module="app.settings", name="CACHE", file="/work/app/settings.py", line=3),
            ("python", "-m", "app", "--workers", "16"),
            "python -m stinter try --immortal app.settings:CACHE -- python -m app --workers {threads}",
        ),
        # A file whose name isn't a module name is __main__; arguments are quoted.
        (
            Holder(module="__main__", name="X", file="/work/my-app.py", line=1),
            ("python", "my-app.py", "two words", "16"),
            "python -m stinter try --immortal __main__:X -- python my-app.py 'two words' {threads}",
        ),
        # No argument is the thread count, or two could be: the command as it was run.
        (
            Holder(module="__main__", name="X", file="/work/app.py", line=1),
            ("python", "app.py"),
            "python -m stinter try --immortal app:X -- python app.py"
            "   (with {threads} where the thread count goes)",
        ),
        (
            Holder(module="__main__", name="X", file="/work/app.py", line=1),
            ("python", "app.py", "16", "16"),
            "python -m stinter try --immortal app:X -- python app.py 16 16"
            "   (with {threads} where the thread count goes)",
        ),
    ],
)
def test_try_command(holder: Holder, command: tuple[str, ...], text: str) -> None:
    found = replace(PARTIAL, holders=(holder,))
    assert report.try_command(found, command, "python") == text


def test_no_try_command_without_a_global_or_a_command() -> None:
    assert report.try_command(replace(PARTIAL, holders=()), RAN, "python") is None
    assert report.try_command(PARTIAL, (), "python") is None
    assert not any(line.startswith("  Test") for line in report.finding(PARTIAL, 1, 1, BASELINE))


@pytest.mark.parametrize(
    ("part", "text"),
    [
        (0.25, "25%"),
        (0.2599, "25%"),
        (0.999, "99%"),
        (0.1, "10%"),
        (0.0999, "9.9%"),
        (0.0149, "1.4%"),
        (0.01, "1%"),
        (0.0004, "0%"),
    ],
)
def test_a_share_is_rounded_down_never_up(part: float, text: str) -> None:
    assert report.at_least(part) == text


@pytest.mark.parametrize(
    ("count", "text"),
    [
        (21, "21"),
        (1234, "1,234"),
        (24.0, "24"),
        (400.4, "400"),
        (9.96, "10"),
        (2.44, "2.4"),
        (0.31, "0.31"),
        (0.042, "0.042"),
        (0, "0"),
    ],
)
def test_ticks_are_whole_until_they_are_too_few_to_be(count: float, text: str) -> None:
    assert report.ticks(count) == text


def test_a_coarse_counters_baseline_is_a_fraction_of_a_tick() -> None:
    coarse = findings.Baseline(uncontended=0.31, timer=0.04, cpu_ticks=9_000_000, rate=64)
    brief = replace(PARTIAL, cycles=round(PARTIAL.samples * 2.44))
    assert report.cost(brief, coarse)[1] == (
        "              (2.4 ticks per drop on average; 0.31 when uncontended on this machine)"
    )


def test_the_cost_lines_carry_the_runs_own_calibration() -> None:
    slow = findings.Baseline(uncontended=1234, timer=16, cpu_ticks=9_000_000_000, rate=64)
    assert report.cost(PARTIAL, slow) == [
        "  Cost        at least 1.3% of the threads' CPU time goes to dropping references to it",
        "              (400 ticks per drop on average; 1,234 when uncontended on this machine)",
    ]


def test_the_thresholds_sentence_says_what_was_applied() -> None:
    loose = findings.Thresholds(min_samples=1, min_cost_ratio=2.5, min_share=0.005)
    assert report.thresholds_text(loose) == (
        "Thresholds: 1 sample, 2 threads, 20% overlap, 2.5x uncontended cost, 0.5% of CPU time."
    )


NEAREST = Handed(
    file="/work/nearest.py",
    line=41,
    argument="query_point",
    text="threading.Thread(target=worker, args=(points, query_point))",
)


def test_handed_to_says_which_call_handed_it_over() -> None:
    assert report.handed_to((NEAREST,)) == (
        "threads at nearest.py:41 as query_point: "
        "threading.Thread(target=worker, args=(points, query_point))"
    )
    bare = replace(NEAREST, argument=None, text=None)
    assert report.handed_to((bare, NEAREST)) == "threads at nearest.py:41 (and 1 other call)"


def test_a_list_fought_over_through_its_items_reads_as_one_finding() -> None:
    items = tuple(
        Field(attribute=f"[{index}]", type_name="float", look=look, samples=600)
        for index, look in enumerate(("0.25", "0.5", "0.75"))
    )
    found = replace(
        PARTIAL,
        type_name="list",
        look="[0.25, 0.5, 0.75]",
        holders=(),
        fields=items,
        handed=(NEAREST,),
    )
    text = report.finding(found, 1, 1, BASELINE)
    assert text[1:3] == [
        "  Object      list  [0.25, 0.5, 0.75]",
        "  Held by     no module global",
    ]
    assert text[3].startswith("  Handed to   threads at nearest.py:41 as query_point: ")
    assert any(
        line.startswith("  Also hot    its [0] (float 0.25), [1] (float 0.5), [2] (float 0.75)")
        for line in text
    )
    # A handle wouldn't stop the items being counted, so there is no "Or".
    assert not any(line.startswith("  Or ") for line in text)
    assert any("array.array('d', query_point)" in line for line in text)


def test_a_finding_nothing_places_says_how_to_find_where_it_was_created() -> None:
    unplaced = replace(PARTIAL, holders=())
    assert "  Created at  not recorded; rerun with --origins" in report.finding(
        unplaced, 1, 1, BASELINE
    )
    assert (
        "  Created at  not found: no name holds it, so the second run couldn't find it again"
        in (report.finding(unplaced, 1, 1, BASELINE, origins=True))
    )
    item = replace(PARTIAL, holders=(Holder("__main__", "R['a']", "/x/app.py", 3, kind="item"),))
    assert any(
        line.startswith("  Created at  not recorded")
        for line in report.finding(item, 1, 1, BASELINE)
    )
    created = replace(item, created=Created("/x/app.py", 7, "traced"))
    text = report.finding(created, 1, 1, BASELINE)
    assert "  Created at  app.py:7" in text
    assert not any("not recorded" in line for line in text)
    # A global's binding line places it: nothing more to say.
    assert not any(
        line.startswith("  Created at") for line in report.finding(PARTIAL, 1, 1, BASELINE)
    )
