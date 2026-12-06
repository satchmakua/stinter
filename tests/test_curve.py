"""`stinter curve`: the pure parts as tables, then the real command on small programs."""

import re
import subprocess
import sys
from pathlib import Path

import pytest

from stinter.curve import (
    CurveError,
    Point,
    compile_rate,
    extract_rate,
    footer,
    format_value,
    header,
    parse_threads,
    row,
    speedup,
    substitute,
)

RATE = r"calls/s=([\d.]+)M"
R1 = str(Path(__file__).parent.parent / "bench" / "r1_partial.py")


def point(threads: int, value: float) -> Point:
    return Point(threads=threads, value=value, samples=(value,))


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("1,2,4,8,16", (1, 2, 4, 8, 16)),
        ("8", (8,)),
        ("1, 2", (1, 2)),
        ("16,1", (16, 1)),
    ],
)
def test_parse_threads_reads_a_comma_separated_list(text: str, expected: tuple[int, ...]) -> None:
    assert parse_threads(text) == expected


@pytest.mark.parametrize("text", ["", "1,,2", "0", "-1", "two", "1.5", "1,2,"])
def test_parse_threads_refuses_anything_else(text: str) -> None:
    with pytest.raises(CurveError, match="--threads takes whole numbers above zero"):
        parse_threads(text)


def test_compile_rate_needs_a_capture_group() -> None:
    with pytest.raises(CurveError, match="capture group"):
        compile_rate(r"calls/s=[\d.]+M")


def test_compile_rate_reports_a_broken_regex() -> None:
    with pytest.raises(CurveError, match="isn't a valid regular expression"):
        compile_rate("calls/s=(")


def test_substitute_replaces_every_placeholder() -> None:
    command = ["python", "app.py", "--workers", "{threads}", "--label=t{threads}"]
    assert substitute(command, 8) == ["python", "app.py", "--workers", "8", "--label=t8"]


def test_substitute_refuses_a_command_without_the_placeholder() -> None:
    with pytest.raises(CurveError, match=r"no \{threads\} in it"):
        substitute(["python", "app.py"], 8)


@pytest.mark.parametrize(
    ("output", "expected"),
    [
        ("calls/s=3.04M  r1_partial shared, 8 threads\n", 3.04),
        ("warming up\ncalls/s=1.00M\ncalls/s=2.50M\ndone\n", 2.5),
        ("nothing useful\n", None),
        ("", None),
        ("calls/s=1.2.3M\n", None),
    ],
)
def test_extract_rate_takes_the_last_matching_line(output: str, expected: float | None) -> None:
    assert extract_rate(output, re.compile(RATE)) == expected


def test_speedup_for_a_rate_is_the_rate_ratio() -> None:
    assert speedup(point(16, 3.0), point(1, 17.3), higher_is_better=True) == pytest.approx(
        3.0 / 17.3
    )


def test_speedup_for_wall_time_is_the_inverse_ratio() -> None:
    assert speedup(point(4, 2.0), point(1, 6.0), higher_is_better=False) == pytest.approx(3.0)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (3.04, "3.04"),
        (240.851, "240.85"),
        (999.994, "999.99"),
        (1234.5, "1,234"),
        (2.5e6, "2,500,000"),
        (0.0428, "0.0428"),
        (0.185, "0.185"),
        (0.5, "0.500"),
        (0.0, "0.00"),
    ],
)
def test_format_value(value: float, expected: str) -> None:
    assert format_value(value) == expected


def test_rows_line_up_under_the_header() -> None:
    baseline = point(1, 17.3)
    lines = [
        header("rate"),
        row(baseline, baseline, higher_is_better=True),
        row(point(16, 3.0), baseline, higher_is_better=True),
    ]
    assert lines == [
        "threads          rate   speedup",
        "      1         17.30     1.00x",
        "     16          3.00     0.17x",
    ]


def test_footer_says_how_and_where() -> None:
    line = footer(5)
    assert line.startswith("Each row is the median of 5 runs, after one warm-up run. Measured on ")
    assert line.endswith(" CPUs.")
    assert footer(1).startswith("Each row is the median of 1 run, after")


def curve(*arguments: str) -> subprocess.CompletedProcess[str]:
    """Run ``python -m stinter curve`` with this interpreter and capture what it prints."""
    return subprocess.run(
        [sys.executable, "-m", "stinter", "curve", *arguments],
        capture_output=True,
        text=True,
        check=False,
    )


def test_curve_reads_rates_from_the_reproducer() -> None:
    result = curve(
        "--threads", "1,2", "--repeat", "1", "--rate", RATE,
        "--", sys.executable, R1, "perthread", "0.1", "{threads}",
    )  # fmt: skip
    assert result.returncode == 0, result.stdout + result.stderr
    lines = result.stdout.splitlines()
    assert lines[0] == header("rate")
    assert re.fullmatch(r" +1 +[\d.,]+ +1\.00x", lines[1])
    assert re.fullmatch(r" +2 +[\d.,]+ +\d+\.\d\dx", lines[2])
    assert lines[3].startswith("Each row is the median of 1 run, after one warm-up run.")
    assert len(lines) == 4


def test_curve_measures_wall_time_without_a_rate() -> None:
    result = curve(
        "--threads", "1,2", "--repeat", "2", "--", sys.executable, "-c", "print({threads})"
    )  # fmt: skip
    assert result.returncode == 0, result.stdout + result.stderr
    lines = result.stdout.splitlines()
    assert lines[0] == header("seconds")
    assert len(lines) == 4


def test_curve_stops_when_the_command_has_no_placeholder() -> None:
    result = curve("--", sys.executable, "-c", "pass")
    assert result.returncode == 1
    assert "no {threads} in it" in result.stderr
    assert result.stdout == ""


def test_curve_stops_when_no_line_matches_the_rate() -> None:
    result = curve(
        "--threads", "1", "--rate", RATE, "--", sys.executable, "-c", "print('t={threads}')"
    )  # fmt: skip
    assert result.returncode == 1
    assert "No output line gave a number for --rate" in result.stderr
    assert "The program's last line was: t=1" in result.stderr


def test_curve_stops_when_the_command_fails() -> None:
    result = curve(
        "--threads", "4", "--", sys.executable, "-c", "raise SystemExit('boom {threads}')"
    )  # fmt: skip
    assert result.returncode == 1
    assert "The command exited with status 1 at 4 threads: boom 4" in result.stderr


def test_curve_stops_when_the_command_cannot_start() -> None:
    result = curve("--threads", "1", "--", "stinter-no-such-program", "{threads}")
    assert result.returncode == 1
    assert "Couldn't start 'stinter-no-such-program'" in result.stderr
