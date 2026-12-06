"""The reproducers in bench/ run and print a rate in the shape `stinter curve` reads."""

import re
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "bench"))
import _harness  # noqa: E402

BENCH = Path(__file__).parent.parent / "bench"
LINE = re.compile(
    r"calls/s=\d+\.\d{2,}M  (\w+) (\w+), (\d+) threads?, 0\.1 s, CPython 3\.\d+\.\d+, GIL (on|off)"
)


def reproducer(*arguments: str) -> subprocess.CompletedProcess[str]:
    """Run one reproducer with this interpreter and capture what it prints."""
    return subprocess.run(
        [sys.executable, str(BENCH / arguments[0]), *arguments[1:]],
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.parametrize(
    ("program", "mode", "threads"),
    [
        ("r1_partial", "shared", 1),
        ("r1_partial", "shared", 2),
        ("r1_partial", "perthread", 2),
        ("r2_modern_di", "shared", 2),
        ("r2_modern_di", "isolated", 2),
        ("lib_pydantic", "shared", 2),
        ("lib_pydantic", "perthread", 2),
        ("lib_msgspec", "shared", 2),
        ("lib_msgspec", "perthread", 2),
        ("lib_jinja2", "shared", 2),
        ("lib_jinja2", "perthread", 2),
        ("r4_ftscaling", "deepcopy", 2),
        ("r4_ftscaling", "object_cfunction", 1),
    ],
)
def test_reproducer_prints_one_rate_line(program: str, mode: str, threads: int) -> None:
    result = reproducer(f"{program}.py", mode, "0.1", str(threads))
    assert result.returncode == 0, result.stderr
    match = LINE.fullmatch(result.stdout.strip())
    assert match is not None, result.stdout
    assert match.group(1, 2, 3) == (program, mode, str(threads))


@pytest.mark.parametrize(
    "arguments",
    [("shared", "0", "2"), ("shared", "1", "0"), ("sideways", "1", "2"), ("shared", "1")],
)
def test_reproducer_refuses_bad_arguments(arguments: tuple[str, ...]) -> None:
    result = reproducer("r1_partial.py", *arguments)
    assert result.returncode == 2
    assert "usage: python bench/r1_partial.py" in result.stderr


@pytest.mark.parametrize(
    ("rate", "text"),
    [
        (3_390_000, "3.39"),
        (290_120_000, "290.12"),
        (185_000, "0.185"),
        (12_340, "0.0123"),
        (999, "0.000999"),
        (0, "0.00"),
    ],
)
def test_a_slow_rate_keeps_three_significant_figures(rate: float, text: str) -> None:
    assert _harness.millions(rate) == text
