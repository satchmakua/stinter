"""The report's wording, pinned (DESIGN.md §6.2)."""

from dataclasses import replace

import pytest

from stinter import findings, report
from stinter.resolve import Field, Holder, Line, Resolved, Unnamed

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

ONE_FINDING = """\
Stinter 0.1 · python 3.15.2 free-threaded · 16 threads · 12.4 s · 1 in 64 shared decrements sampled

Finding 1 of 1: reference-count contention
  Object      functools.partial  functools.partial(<function f>, 1)
  Held by     the global SHARED in partial_toy.py, set at line 19
  Shared by   16 threads, two or more of them at once in 99% of 10 ms windows
  Cost        412 time stamp ticks per drop (median)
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
threads, 20% overlap."""

NOTHING = """\
Stinter 0.1 · python 3.15.2 free-threaded · 16 threads · 12.4 s · 1 in 64 shared decrements sampled

No reference-count contention found. If the program still doesn't scale, look at lock
waits (samply shows time in `_PyMutex_LockTimed` and `_PyCriticalSection_BeginSlow`) and
at work that isn't parallel. Samples dropped: 0. Thresholds: 200 samples, 2 threads, 20%
overlap."""


def test_one_finding_reads_as_the_design_has_it() -> None:
    verdict = findings.judge([PARTIAL], [])
    assert report.render(FACTS, verdict) == ONE_FINDING


def test_nothing_found_says_so_plainly() -> None:
    assert report.render(FACTS, findings.judge([], [])) == NOTHING
    assert report.NOTHING_FOUND.startswith("No reference-count contention found. If the program")


def test_the_closing_counts_what_is_not_shown() -> None:
    alone = replace(PARTIAL, address=2, threads=1)
    brief = Unnamed(type_name="dict", lines=(), samples=400, threads=4)
    verdict = findings.judge([PARTIAL, alone], [brief])
    assert report.closing(verdict, dropped=1234) == (
        "Nothing else passed the thresholds. 1 shared but uncontended object and 1 short-lived\n"
        "object are not shown. Samples dropped: 1,234. Thresholds: 200 samples, 2 threads, 20%\n"
        "overlap."
    )


def test_objects_that_were_never_pinned_are_not_called_nothing() -> None:
    line = replace(PARTIAL.lines[0], file="/work/server.py", line=41)
    brief = Unnamed(type_name="dict", lines=(line,), samples=400, threads=4)
    gone = Unnamed(type_name=None, lines=(), samples=300, threads=4)
    text = report.closing(findings.judge([], [brief, gone]), dropped=0)
    assert text.startswith(
        "No finding has a name: 2 objects passed the thresholds but couldn't be kept alive to"
    )
    assert "The busiest is a dict, touched at server.py:41." in text
    assert "No reference-count contention found" not in text

    text = report.closing(findings.judge([], [gone]), dropped=0)
    assert "1 object passed" in text
    assert "The busiest is a object of a type that is gone too." in text


def test_two_findings_are_numbered_and_separated() -> None:
    second = replace(PARTIAL, address=2, cycles=10, holders=(), fields=(), look=None)
    text = report.render(FACTS, findings.judge([second, PARTIAL], []))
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
    lines = report.finding(found, 1, 1)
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
