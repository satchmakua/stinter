"""`stinter run`, end to end: the real module in a subprocess, on the reproducers."""

import os
import platform
import subprocess
import sys
from pathlib import Path

import pytest

from stinter import __version__, report
from stinter.interpreter import GIL_REFUSAL, current, refusal

BENCH = Path(__file__).parent.parent / "bench"

pytestmark = pytest.mark.skipif(
    refusal(current()) is not None or platform.machine() != "x86_64",
    reason="needs free-threaded CPython 3.14 or 3.15 on Linux x86-64 with the GIL off",
)
only_3_15 = pytest.mark.skipif(
    sys.version_info < (3, 15),
    reason="CPython issue 159157 is a 3.15 regression: on 3.14 R1 scales and nothing is shared",
)


def stinter_run(
    *arguments: str, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "stinter", "run", *arguments],
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, **(env or {})},
    )


def line_of(file: Path, text: str) -> int:
    lines = file.read_text().splitlines()
    return next(number for number, line in enumerate(lines, 1) if line.strip() == text)


def paragraph(text: str) -> str:
    return " ".join(text.split())


@only_3_15
def test_r1_is_one_finding_naming_the_partial_bound_to_shared() -> None:
    source = BENCH / "r1_partial.py"
    result = stinter_run("--", sys.executable, str(source), "shared", "0.5", "8")
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    lines = result.stdout.splitlines()

    # The program's own output comes first, untouched; then the report.
    assert lines[0].startswith("calls/s=")
    assert lines[0].endswith(
        f"r1_partial shared, 8 threads, 0.5 s, CPython {platform.python_version()}, GIL off"
    )
    assert lines[1] == ""
    assert lines[2].startswith(
        f"Stinter {__version__} · python {platform.python_version()} free-threaded · "
    )
    assert lines[2].endswith("· 1 in 64 shared decrements sampled")

    bound = line_of(source, "SHARED = functools.partial(f, 1)")
    called = line_of(source, "SHARED()")
    assert lines[4:9] == [
        "Finding 1 of 1: reference-count contention",
        "  Object      functools.partial  functools.partial(<function f>, 1)",
        f"  Held by     the global SHARED in r1_partial.py, set at line {bound}",
        lines[7],
        lines[8],
    ]
    assert lines[7].startswith("  Shared by   8 threads, two or more of them at once in ")
    assert lines[8].startswith("  Cost        ")
    assert lines[9] == (
        f"  Touched at  r1_partial.py:{called}   SHARED()   8 threads   100% of samples   "
        "inside C: partial_vectorcall"
    )
    assert lines[10] == (
        "  Also hot    its .args (tuple (1,)), .func (function f), .keywords (dict {}): same lines"
    )
    assert "LocalWrapper(SHARED)" in result.stdout
    assert (
        f"  Test  {sys.executable} -m stinter try --immortal r1_partial:SHARED "
        f"-- {sys.executable} {source} shared 0.5 {{threads}}"
    ) in result.stdout
    assert "Nothing else passed the thresholds." in result.stdout
    assert "Samples dropped: 0." in paragraph(result.stdout)


def test_the_per_thread_control_is_no_finding() -> None:
    result = stinter_run(
        "--", sys.executable, str(BENCH / "r1_partial.py"), "perthread", "0.5", "8"
    )
    assert result.returncode == 0, result.stderr
    assert "Finding" not in result.stdout
    assert report.NOTHING_FOUND in paragraph(result.stdout)
    assert "Samples dropped: 0." in paragraph(result.stdout)


def test_r2_names_the_singleton() -> None:
    result = stinter_run("--", sys.executable, str(BENCH / "r2_modern_di.py"), "shared", "0.5", "8")
    assert result.returncode == 0, result.stderr
    assert "Finding 1 of " in result.stdout
    # The singleton every thread resolves is named: as a finding, or under the cache
    # entry that holds it.
    assert "Service object" in result.stdout
    assert "r2_modern_di.py:" in result.stdout
    if sys.version_info >= (3, 15):
        # Which finding comes first is not pinned: the cache entry and the container
        # cost about the same, and a 4-core machine orders them the other way round.
        assert "Also hot    its .cache (__main__.Service object): same lines" in result.stdout
        assert (
            "  Held by     the global CONTAINER in r2_modern_di.py, set at line " in result.stdout
        )


def test_the_program_s_exit_status_and_arguments_pass_through() -> None:
    result = stinter_run(
        "--no-repr",
        "--",
        sys.executable,
        "-c",
        "import sys; print(sys.argv[1:]); sys.exit(3)",
        "a",
        "b",
    )
    assert result.returncode == 3
    assert result.stdout.splitlines()[0] == "['a', 'b']"
    assert report.NOTHING_FOUND in paragraph(result.stdout)


def test_a_program_that_raises_still_gets_its_traceback_and_a_report() -> None:
    result = stinter_run("--", sys.executable, "-c", "raise ValueError('boom')")
    assert result.returncode == 1
    assert "ValueError: boom" in result.stderr
    assert "shared decrements sampled" in result.stdout


@pytest.mark.parametrize(
    ("command", "says"),
    [
        (["--"], "Give the command to run after --"),
        (["--", "ls"], "ls starts something else"),
        (["--", sys.executable, "-X", "dev", "x.py"], "its option -X can't be applied now"),
    ],
)
def test_commands_that_cannot_run_here_are_refused(command: list[str], says: str) -> None:
    result = stinter_run(*command)
    assert result.returncode == 2
    assert says in result.stderr
    assert result.stdout == ""


def test_with_the_gil_on_it_refuses_in_the_design_s_words() -> None:
    result = stinter_run("--", sys.executable, "-c", "print('ran')", env={"PYTHON_GIL": "1"})
    assert result.returncode == 1
    assert result.stderr.strip() == GIL_REFUSAL
    assert result.stdout == ""


def test_a_tap_that_cannot_start_leaves_the_program_running_unprofiled() -> None:
    result = stinter_run("--rate", "0", "--", sys.executable, "-c", "print('ran')")
    assert result.returncode == 0
    assert result.stdout == "ran\n"
    assert result.stderr.strip() == (
        "Not profiling. The sampling rate must be between 1 and 1000000, not 0. "
        "The program runs as it would without Stinter."
    )


def test_no_pin_reports_by_type_only() -> None:
    result = stinter_run(
        "--no-pin", "--", sys.executable, str(BENCH / "r2_modern_di.py"), "shared", "0.5", "8"
    )
    assert result.returncode == 0, result.stderr
    assert "Finding" not in result.stdout
    assert "No finding has a name:" in paragraph(result.stdout)
    assert "couldn't be kept alive to be named" in paragraph(result.stdout)
