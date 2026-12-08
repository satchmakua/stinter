"""bench/hunt.py: reading what the tools print, judging the gains, and writing the page."""

import json
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from stinter.interpreter import current, refusal
from stinter.resolve import Holder, Resolved

sys.path.insert(0, str(Path(__file__).parent.parent / "bench"))
import hunt  # noqa: E402

TRY_OUTPUT = """\
Immortal: SHARED and its .args, .func and .keywords, hot with it when profiled at 16 threads.

threads        before  SHARED immortal      gain
      1         32.36            38.74     1.20x
     16          3.12         1,290.12   413.50x
Rates as the program printed them; gain is immortal over before.
"""


NOBODY = Resolved(
    address=1,
    type_name="t",
    look=None,
    holders=(),
    fields=(),
    lines=(),
    samples=1,
    threads=1,
    windows=1,
    overlap_windows=1,
    cycles=1,
    median_cycles=1,
)


def point(threads: int, rate: float) -> hunt.Point:
    return hunt.Point(threads=threads, rate=rate, samples=[rate])


def finding(
    name: str = "SHARED", tried: list[hunt.Tried] | None = None, target: str | None = "m:SHARED"
) -> hunt.Finding:
    return hunt.Finding(
        name=name,
        type="functools.partial",
        share=0.25,
        target=target,
        immortal="",
        tried=tried or [],
        problem=None,
    )


def result(name: str, written: list[hunt.Point], findings: list[hunt.Finding]) -> hunt.Result:
    return hunt.Result(
        name=name,
        load=23.0,
        curves={hunt.AS_WRITTEN: written},
        findings=findings,
        fixed_findings=None,
        problem=None,
    )


def dataset(python: str, results: dict[str, hunt.Result]) -> hunt.Dataset:
    return hunt.Dataset(
        format=hunt.FORMAT,
        python=python,
        system="Linux 6.18.58.1-microsoft-standard-WSL2",
        machine="x86_64",
        processor="AMD Ryzen 9 8940HX with Radeon Graphics",
        cpus=32,
        commit="17bb674c0ffee",
        date="2026-12-05",
        settings=hunt.Measured(threads=[1, 16], repeat=5, seconds=2.0, points=10, tries=3),
        results=results,
    )


def test_parse_tried_reads_every_row_and_the_separators() -> None:
    assert hunt.parse_tried(TRY_OUTPUT) == [
        {"threads": 1, "before": 32.36, "immortal": 38.74},
        {"threads": 16, "before": 3.12, "immortal": 1290.12},
    ]
    assert hunt.immortal_line(TRY_OUTPUT).startswith("Immortal: SHARED and its")
    assert hunt.parse_tried("threads before\nnothing\n") == []
    assert hunt.immortal_line("") == ""


@pytest.mark.parametrize(
    ("module", "name", "expected"),
    [
        ("__main__", "SHARED", "r1_partial:SHARED"),
        ("markupsafe", "Markup", "markupsafe:Markup"),
        ("ftscalingbench", "MyEnum.X", "ftscalingbench:MyEnum.X"),
    ],
)
def test_target_of_names_the_script_for_main(module: str, name: str, expected: str) -> None:
    found = replace(NOBODY, holders=(Holder(module=module, name=name, file=None, line=None),))
    assert hunt.target_of(found, "r1_partial.py") == expected
    assert hunt.target_of(NOBODY, "x.py") is None


@pytest.mark.parametrize(
    ("rows", "expected", "judged"),
    [
        ([], None, "not tried"),
        ([{"threads": 16, "before": 3.0, "immortal": 3.2}], 3.2 / 3.0, "false: under 10%"),
        ([{"threads": 16, "before": 3.0, "immortal": 3.3}], 1.1, "real"),
        ([{"threads": 16, "before": 3.0, "immortal": 2.0}], 2 / 3, "false: under 10%"),
    ],
)
def test_gain_reads_the_last_row_and_10_percent_makes_it_real(
    rows: list[hunt.Tried], expected: float | None, judged: str
) -> None:
    worth = hunt.gain(finding(tried=rows))
    assert worth == pytest.approx(expected) if expected is not None else worth is None
    assert hunt.verdict(finding(tried=rows)) == judged


def test_a_finding_nothing_holds_says_why_it_was_not_tried() -> None:
    assert hunt.verdict(finding(target=None)) == "not tried: no module global holds it"


@pytest.mark.parametrize(
    ("rates", "expected", "r4"),
    [
        ([10.0, 2.0], 0.2, True),
        ([10.0, 30.0], 3.0, True),  # under a quarter of 16x
        ([10.0, 80.0], 8.0, False),
        ([10.0], None, False),
    ],
)
def test_r4_is_under_a_quarter_of_perfect_scaling(
    rates: list[float], expected: float | None, r4: bool
) -> None:
    points = [point(threads, rate) for threads, rate in zip([1, 16], rates, strict=False)]
    assert hunt.speedup(points) == pytest.approx(expected) if expected else True
    assert hunt.in_r4(result("r4-x", points, [])) is r4


def test_r4_bar_follows_the_thread_count() -> None:
    # 2.5x is a finding at 16 threads and scaling at 4.
    assert hunt.in_r4(result("r4-x", [point(1, 1.0), point(16, 2.5)], []))
    assert not hunt.in_r4(result("r4-x", [point(1, 1.0), point(4, 2.5)], []))


def test_label_lifts_lift_only_labels_too_close_to_the_one_below() -> None:
    assert hunt.label_lifts([3.7, 78.75, 81.96]) == [0.0, 0.0, 11.0]
    assert hunt.label_lifts([1.0, 1.1, 1.2, 10.0]) == [0.0, 11.0, 22.0, 0.0]


def test_processor_name_and_head_commit(tmp_path: Path) -> None:
    assert hunt.processor_name("processor\t: 0\nmodel name\t: AMD Ryzen 9\n") == "AMD Ryzen 9"
    assert hunt.processor_name("") == ""
    git = tmp_path / ".git"
    (git / "refs" / "heads").mkdir(parents=True)
    (git / "HEAD").write_text("ref: refs/heads/main\n")
    (git / "packed-refs").write_text("# pack-refs\nabc123 refs/heads/main\n")
    assert hunt.head_commit(git) == "abc123"
    (git / "refs" / "heads" / "main").write_text("def456\n")
    assert hunt.head_commit(git) == "def456"
    (git / "HEAD").write_text("0123abcd\n")
    assert hunt.head_commit(git) == "0123abcd"
    assert hunt.head_commit(tmp_path / "missing") == ""


def test_merge_keeps_the_programs_a_partial_run_left_out() -> None:
    old = dataset("3.15.2", {"r1": result("r1", [], []), "r3": result("r3", [], [])})
    new = dataset("3.15.2", {"r1": result("r1", [point(1, 2.0)], [])})
    merged = hunt.merge(old, new)
    assert set(merged["results"]) == {"r1", "r3"}
    assert merged["results"]["r1"]["curves"][hunt.AS_WRITTEN] == [point(1, 2.0)]
    assert hunt.merge(None, new) is new
    assert "commit" not in merged["results"]["r1"]
    assert merged["results"]["r3"]["commit"] == "17bb674c0ffee"
    assert merged["results"]["r3"]["date"] == "2026-12-05"


def test_the_page_names_each_run_a_merged_file_holds() -> None:
    data = dataset("3.15.2", {"r1": result("r1", [], []), "r4-deepcopy": result("r4-x", [], [])})
    assert hunt.provenance(data) == "measured 2026-12-05 at commit `17bb674`"
    data["results"]["r1"]["commit"] = "0123456789"
    data["results"]["r1"]["date"] = "2026-12-04"
    assert hunt.provenance(data) == (
        "measured R1 on 2026-12-04 at commit `0123456`; R4 on 2026-12-05 at commit `17bb674`"
    )


def test_page_puts_both_interpreters_newest_first_and_judges_each_finding() -> None:
    tried = [hunt.Tried(threads=16, before=3.0, immortal=90.0)]
    newer = dataset(
        "3.15.2",
        {
            "r1": result("r1", [point(1, 30.0), point(16, 3.0)], [finding(tried=tried)]),
            "r4-deepcopy": result(
                "r4-deepcopy",
                [point(1, 1.0), point(16, 0.5)],
                [finding("_atomic_types", [{"threads": 16, "before": 0.5, "immortal": 0.52}])],
            ),
            "r4-pymethod": result("r4-pymethod", [point(1, 1.0), point(16, 8.0)], []),
        },
    )
    older = dataset("3.14.10", {"r1": result("r1", [point(1, 30.0), point(16, 28.0)], [])})
    page = hunt.render([older, newer])
    assert page.index("**CPython 3.15.2**") < page.index("**CPython 3.14.10**")
    assert "| R1: one functools.partial | 3.15.2 | 3.00, 0.10x | – | SHARED |" in page
    assert "| `SHARED` | `functools.partial` | 25.0% | 30.00x | real |" in page
    assert "| `_atomic_types` | `functools.partial` | 25.0% | 1.04x | false: under 10% |" in page
    assert "| `deepcopy` | **0.50x** | – |" in page
    assert "| `pymethod` | 8.00x | – |" in page
    assert "| ftscalingbench `pymethod` | 3.15.2 | none |" in page
    assert "](svg/r1-3.15.2.svg)" in page
    assert "](svg/r4-deepcopy-3.15.2.svg)" in page
    assert "svg/r4-pymethod" not in page
    assert "under 4x" in page
    assert "median of 5 runs of 2 s" in page


@pytest.mark.skipif(
    refusal(current()) is not None,
    reason="needs free-threaded CPython 3.14 or 3.15 on Linux, x86-64 or aarch64, GIL off",
)
def test_quick_hunt_writes_the_data_the_charts_and_the_page(tmp_path: Path) -> None:
    run = subprocess.run(
        [
            sys.executable,
            str(hunt.BENCH / "hunt.py"),
            "--quick",
            "--only",
            "local",
            "--out",
            str(tmp_path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert run.returncode == 0, run.stdout + run.stderr
    data = json.loads(next((tmp_path / "data").glob("cpython-*.json")).read_text())
    assert data["results"]["local"]["findings"] == []
    assert len(data["results"]["local"]["curves"][hunt.AS_WRITTEN]) == 2
    assert (tmp_path / "svg" / hunt.chart_name("local", data["python"])).exists()
    assert "A control: thread-local arithmetic" in (tmp_path / "README.md").read_text()


def test_only_refuses_a_name_it_does_not_know() -> None:
    run = subprocess.run(
        [sys.executable, str(hunt.BENCH / "hunt.py"), "--only", "r9"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert run.returncode == 2
    assert "--only takes these names" in run.stderr


@pytest.mark.parametrize(
    ("rows", "target", "says"),
    [
        (
            [hunt.Tried(threads=16, before=1.0, immortal=1.3)],
            "m:SHARED",
            "`SHARED`, 1.30x: shared by the fix too",
        ),
        (
            [hunt.Tried(threads=16, before=1.0, immortal=1.02)],
            "m:SHARED",
            "`SHARED`, 1.02x: a false finding",
        ),
        ([], None, "`SHARED`: a false finding"),
    ],
)
def test_a_control_finding_is_false_unless_try_says_it_is_worth_10_percent(
    rows: list[hunt.Tried], target: str | None, says: str
) -> None:
    assert hunt.control_verdict(finding(tried=rows, target=target)) == says
