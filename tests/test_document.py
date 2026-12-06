"""The saved report: what `stinter.report/1` holds, and that it reads back unchanged."""

import copy
import json
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from stinter import document, findings, report
from stinter.handoff import Handed
from stinter.resolve import Field, Holder, Line, Resolved, Unnamed

FACTS = report.RunFacts(
    version="0.1",
    python="3.15.2",
    threads=17,
    seconds=12.437218,
    rate=64,
    dropped=3,
    pinned_any=True,
    command=("python3.15t", "partial_toy.py", "shared", "2", "16"),
    interpreter="python3.15t",
    system="Linux 6.18.58.1-microsoft-standard-WSL2",
    machine="x86_64",
    cpus=32,
    started="2026-12-04T09:15:00+00:00",
)
PARTIAL = Resolved(
    # A real address: wider than the 53 bits a JSON number keeps whole.
    address=0x7F3A_1C2D_E010_0040,
    type_name="functools.partial",
    look="functools.partial(<function f>, 1)",
    holders=(
        Holder(module="__main__", name="SHARED", file="/work/partial_toy.py", line=19),
        Holder(module="settings", name="ALSO", file=None, line=None),
    ),
    fields=(
        Field(attribute="args", type_name="tuple", look="(1,)", samples=1700),
        Field(attribute=None, type_name="dict", look=None, samples=1600),
    ),
    lines=(
        Line(
            file="/work/partial_toy.py",
            line=30,
            function="worker",
            text="fn(2)",
            caller="partial_vectorcall",
            samples=4000,
            threads=16,
        ),
        Line(
            file="/work/partial_toy.py",
            line=31,
            function="worker",
            text=None,
            caller=None,
            samples=1000,
            threads=3,
        ),
    ),
    samples=5000,
    threads=16,
    windows=100,
    overlap_windows=99,
    cycles=2_000_000,
    median_cycles=412,
)
HANDED = Handed(
    file="/work/nearest.py",
    line=41,
    argument="query_point",
    text="threading.Thread(target=worker, args=(points, query_point))",
)
CALM = replace(
    PARTIAL,
    address=0x2000,
    holders=(),
    fields=(),
    look=None,
    overlap_windows=0,
    handed=(HANDED,),
)
BRIEF = Unnamed(
    address=0x3000,
    type_name="dict",
    lines=(replace(PARTIAL.lines[0], samples=400, threads=4),),
    samples=400,
    threads=4,
    windows=10,
    overlap_windows=9,
    cycles=320_000,
    median_cycles=400,
)
GONE = replace(BRIEF, address=0x4000, type_name=None, lines=(), samples=300, cycles=200_000)
BASELINE = findings.Baseline(
    uncontended=21, timer=16, cpu_ticks=491_520_000.5, rate=64, ticks_per_second=2.39e9
)
VERDICT = findings.judge(
    [PARTIAL, CALM], [BRIEF, GONE], BASELINE, findings.Thresholds(min_share=0.005)
)


def saved() -> Any:
    """The document as a reader of the file gets it."""
    return json.loads(document.dumps(FACTS, VERDICT))


def test_a_saved_report_reads_back_as_it_was_written() -> None:
    assert (VERDICT.findings, VERDICT.uncontended) == ((PARTIAL,), (CALM,))
    assert VERDICT.short_lived == (BRIEF, GONE)
    _, facts, verdict = document.loads(document.dumps(FACTS, VERDICT))
    assert facts == FACTS
    assert verdict == VERDICT


@pytest.mark.parametrize("everything", [False, True])
def test_a_saved_report_prints_as_the_run_printed_it(everything: bool) -> None:
    _, facts, verdict = document.loads(document.dumps(FACTS, VERDICT))
    assert report.render(facts, verdict, everything=everything) == report.render(
        FACTS, VERDICT, everything=everything
    )


def test_reading_judges_nothing_again() -> None:
    # Under thresholds nothing would pass today, the finding the run made is still one.
    strict = replace(VERDICT, thresholds=findings.Thresholds(min_samples=10**9))
    _, _, verdict = document.loads(document.dumps(FACTS, strict))
    assert verdict.findings == (PARTIAL,)
    assert verdict.thresholds.min_samples == 10**9


def test_the_document_is_versioned_and_says_where_it_was_measured() -> None:
    written = saved()
    assert written["format"] == "stinter.report/1"
    assert list(written) == [
        "format",
        "run",
        "calibration",
        "thresholds",
        "findings",
        "uncontended",
        "short_lived",
    ]
    assert written["run"] == {
        "stinter": "0.1",
        "python": "3.15.2",
        "command": ["python3.15t", "partial_toy.py", "shared", "2", "16"],
        "interpreter": "python3.15t",
        "started": "2026-12-04T09:15:00+00:00",
        "seconds": 12.437218,
        "threads": 17,
        "rate": 64,
        "dropped": 3,
        "pinned_any": True,
        "origins": False,
        "system": "Linux 6.18.58.1-microsoft-standard-WSL2",
        "machine": "x86_64",
        "cpus": 32,
    }
    assert written["calibration"] == {
        "uncontended_cycles": 21,
        "timer_cycles": 16,
        "cpu_ticks": 491_520_000.5,
        "ticks_per_second": 2.39e9,
        "cpu_seconds": 491_520_000.5 / 2.39e9,
    }
    assert written["thresholds"] == {
        "min_samples": 200,
        "min_threads": 2,
        "min_overlap": 0.2,
        "min_cost_ratio": 1.5,
        "min_share": 0.005,
    }


def test_a_finding_holds_what_the_design_lists() -> None:
    (found,) = saved()["findings"]
    assert found == {
        "address": "0x7f3a1c2de0100040",
        "type": "functools.partial",
        "repr": "functools.partial(<function f>, 1)",
        "holders": [
            {
                "module": "__main__",
                "name": "SHARED",
                "file": "/work/partial_toy.py",
                "line": 19,
                "kind": "global",
            },
            {"module": "settings", "name": "ALSO", "file": None, "line": None, "kind": "global"},
        ],
        "origin": {"how": "bound", "file": "/work/partial_toy.py", "line": 19},
        "handed": [],
        "role": None,
        "extension": None,
        "created": None,
        "threads": 16,
        "samples": 5000,
        "windows": 100,
        "overlap_windows": 99,
        "overlap": 0.99,
        "cycles": 2_000_000,
        "median_cycles": 412,
        "cost_ratio": 400 / 21,
        "estimated_ticks": (2_000_000 - 5000 * 16) * 64,
        "cost_share": (2_000_000 - 5000 * 16) * 64 / 491_520_000.5,
        "lines": [
            {
                "file": "/work/partial_toy.py",
                "line": 30,
                "function": "worker",
                "text": "fn(2)",
                "c_caller": "partial_vectorcall",
                "threads": 16,
                "samples": 4000,
                "share": 0.8,
            },
            {
                "file": "/work/partial_toy.py",
                "line": 31,
                "function": "worker",
                "text": None,
                "c_caller": None,
                "threads": 3,
                "samples": 1000,
                "share": 0.2,
            },
        ],
        "related": [
            {"attribute": "args", "type": "tuple", "repr": "(1,)", "samples": 1700},
            {"attribute": None, "type": "dict", "repr": None, "samples": 1600},
        ],
        "fixes": ["copy-per-thread", "thread-local-handle", "borrowed-reference"],
        "try": (
            "python3.15t -m stinter try --immortal partial_toy:SHARED "
            "-- python3.15t partial_toy.py shared 2 {threads}"
        ),
    }


def test_the_rest_have_the_same_keys_and_nothing_to_fix() -> None:
    written = saved()
    keys = set(written["findings"][0])
    (calm,) = written["uncontended"]
    brief, gone = written["short_lived"]
    assert set(calm) == set(brief) == set(gone) == keys
    # No global holds it, so where it came from is the line that handed it to threads;
    # and it is not a finding.
    assert (calm["holders"], calm["fixes"], calm["try"]) == ([], [], None)
    assert calm["origin"] == {"how": "handed", "file": "/work/nearest.py", "line": 41}
    assert calm["handed"] == [
        {
            "file": "/work/nearest.py",
            "line": 41,
            "argument": "query_point",
            "text": "threading.Thread(target=worker, args=(points, query_point))",
        }
    ]
    assert (brief["origin"], brief["handed"]) == (None, [])
    assert calm["overlap"] == 0.0
    assert (brief["address"], brief["type"], brief["repr"]) == ("0x3000", "dict", None)
    assert (brief["holders"], brief["related"], brief["fixes"], brief["try"]) == ([], [], [], None)
    assert brief["lines"][0]["share"] == 1.0
    assert (gone["type"], gone["lines"]) == (None, [])


def test_a_document_from_before_hand_offs_and_holder_kinds_still_reads() -> None:
    written = saved()
    for group in ("findings", "uncontended", "short_lived"):
        for entry in written[group]:
            del entry["handed"]
        del entry["created"], entry["role"], entry["extension"]
        for holder in entry["holders"]:
            del holder["kind"]
    del written["run"]["origins"]
    _, verdict = document.parse(written)
    assert verdict.uncontended[0].handed == ()
    assert verdict.findings[0].holders[0].kind == "global"


def test_without_a_tick_rate_no_cpu_seconds_are_claimed() -> None:
    blank = replace(VERDICT, baseline=replace(BASELINE, ticks_per_second=0.0))
    assert document.build(FACTS, blank)["calibration"] == {
        "uncontended_cycles": 21,
        "timer_cycles": 16,
        "cpu_ticks": 491_520_000.5,
        "ticks_per_second": 0.0,
        "cpu_seconds": None,
    }


def test_the_file_is_ascii_and_ends_with_a_newline() -> None:
    odd = replace(PARTIAL, look="'café · \U0001f40d'")
    text = document.dumps(FACTS, findings.judge([odd], [], BASELINE))
    assert text.isascii()
    assert text.endswith("}\n")
    _, _, verdict = document.loads(text)
    assert verdict.findings[0].look == odd.look


def test_keys_a_later_stinter_adds_are_ignored() -> None:
    written = saved()
    written["heap_map"] = {"pages": 12}
    written["run"]["hostname"] = "somewhere"
    written["findings"][0]["created_at"] = {"file": "x.py", "line": 1}
    written["findings"][0]["lines"][0]["column"] = 4
    # What is worked out from the rest is never read back, so it can't disagree.
    written["findings"][0]["cost_share"] = "a lot"
    _, facts, verdict = document.loads(json.dumps(written))
    assert (facts, verdict) == (FACTS, VERDICT)


def change(path: tuple[str | int, ...], value: object) -> Any:
    """The saved document with one value replaced; `KeyError` as the value removes it."""
    written = copy.deepcopy(saved())
    target = written
    for step in path[:-1]:
        target = target[step]
    if value is KeyError:
        del target[path[-1]]
    else:
        target[path[-1]] = value
    return written


@pytest.mark.parametrize(
    ("damaged", "complaint"),
    [
        ([1, 2], "it should be a JSON object"),
        ({}, 'it has no "format": "stinter.report/1"'),
        ({"format": "samply/1"}, 'it has no "format": "stinter.report/1"'),
        ({"format": 1}, "format should be a string"),
        (
            {"format": "stinter.report/2"},
            "it is a stinter.report/2 report, written by a newer Stinter; "
            "this one reads stinter.report/1",
        ),
        (change(("run",), KeyError), "run is missing"),
        (change(("run",), []), "run should be a JSON object"),
        (change(("run", "threads"), KeyError), "run.threads is missing"),
        (change(("run", "threads"), "16"), "run.threads should be a whole number"),
        (change(("run", "threads"), True), "run.threads should be a whole number"),
        (change(("run", "threads"), 16.5), "run.threads should be a whole number"),
        (change(("run", "seconds"), None), "run.seconds should be a number"),
        (change(("run", "pinned_any"), 0), "run.pinned_any should be true or false"),
        (change(("run", "command"), "python x.py"), "run.command should be a list"),
        (change(("run", "command"), ["python", 3]), "run.command should be a list of strings"),
        (change(("calibration", "timer_cycles"), KeyError), "calibration.timer_cycles is missing"),
        (change(("thresholds", "min_share"), "1%"), "thresholds.min_share should be a number"),
        (change(("findings",), {}), "findings should be a list"),
        (change(("findings", 0), "SHARED"), "findings[0] should be a JSON object"),
        (change(("findings", 0, "type"), None), "findings[0].type should be a string"),
        (
            change(("findings", 0, "address"), "SHARED"),
            "findings[0].address should be an address such as 0x7f00",
        ),
        (
            change(("findings", 0, "address"), 4096),
            "findings[0].address should be a string",
        ),
        (
            change(("findings", 0, "lines", 1, "line"), KeyError),
            "findings[0].lines[1].line is missing",
        ),
        (
            change(("findings", 0, "holders", 0, "line"), "19"),
            "findings[0].holders[0].line should be a whole number",
        ),
        (
            change(("uncontended", 0, "related"), None),
            "uncontended[0].related should be a list",
        ),
        (
            change(("short_lived", 1, "median_cycles"), KeyError),
            "short_lived[1].median_cycles is missing",
        ),
    ],
)
def test_a_document_that_is_not_a_report_is_refused_with_the_reason(
    damaged: object, complaint: str
) -> None:
    with pytest.raises(document.NotAReport) as refused:
        document.parse(damaged)
    assert str(refused.value) == complaint


def test_text_that_is_not_json_is_refused() -> None:
    with pytest.raises(document.NotAReport, match=r"^it is not JSON \("):
        document.loads("Stinter 0.1 · python 3.15.2")


def stinter_report(*arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "stinter", "report", *arguments],
        capture_output=True,
        text=True,
        check=False,
    )


def test_report_prints_a_saved_report_again(tmp_path: Path) -> None:
    file = tmp_path / "saved.json"
    document.save(str(file), FACTS, VERDICT)

    result = stinter_report(str(file))
    assert (result.returncode, result.stderr) == (0, "")
    assert result.stdout == report.render(FACTS, VERDICT) + "\n"
    assert "2 short-lived objects are listed with --all." in " ".join(result.stdout.split())

    listed = stinter_report(str(file), "--all")
    assert (listed.returncode, listed.stderr) == (0, "")
    assert listed.stdout == report.render(FACTS, VERDICT, everything=True) + "\n"
    assert "Shared but uncontended 1 of 1\n" in listed.stdout
    assert "Short-lived 2 of 2\n" in listed.stdout


@pytest.mark.parametrize("options", [("--json",), ("--json", "--all")])
def test_report_json_prints_the_whole_document(tmp_path: Path, options: tuple[str, ...]) -> None:
    file = tmp_path / "saved.json"
    written = saved()
    written["heap_map"] = {"pages": 12}
    file.write_text(json.dumps(written))
    result = stinter_report(str(file), *options)
    assert (result.returncode, result.stderr) == (0, "")
    # Keys this Stinter doesn't know are passed on, not dropped.
    assert json.loads(result.stdout) == written


def test_report_says_why_it_cannot_print_a_file(tmp_path: Path) -> None:
    missing = tmp_path / "nothing.json"
    result = stinter_report(str(missing))
    assert (result.returncode, result.stdout) == (1, "")
    assert result.stderr == f"Can't read {missing}: No such file or directory.\n"

    other = tmp_path / "other.json"
    other.write_text('{"traceEvents": []}')
    result = stinter_report(str(other), "--json")
    assert (result.returncode, result.stdout) == (1, "")
    assert result.stderr == (
        f'{other} is not a Stinter report: it has no "format": "stinter.report/1".\n'
    )

    damaged = tmp_path / "damaged.json"
    damaged.write_text(json.dumps(change(("findings", 0, "samples"), KeyError)))
    result = stinter_report(str(damaged))
    assert (result.returncode, result.stdout) == (1, "")
    assert result.stderr == (
        f"{damaged} is not a Stinter report: findings[0].samples is missing.\n"
    )

    binary = tmp_path / "binary.json"
    binary.write_bytes(b"\xff\xfe\x00")
    result = stinter_report(str(binary))
    assert (result.returncode, result.stdout) == (1, "")
    assert result.stderr == f"{binary} is not a Stinter report: it is not text.\n"


def test_report_needs_a_file() -> None:
    result = stinter_report()
    assert result.returncode == 2
    assert "FILE" in result.stderr
