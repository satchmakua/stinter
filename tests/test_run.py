"""`stinter run`, end to end: the real module in a subprocess, on the reproducers."""

import os
import platform
import re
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
# How hard the threads fight is the machine's to say. With few cores a drop can cost about
# what an uncontended one does, and then nothing passes the cost thresholds.
FEW_CORES = (os.process_cpu_count() or 1) < 8


def needs_a_fight(fought: bool) -> None:
    """Skips the rest of a test when this machine's cores are too few for a finding."""
    if not fought and FEW_CORES:
        pytest.skip("too few cores here for the threads to fight over the object")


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
    needs_a_fight(
        "Finding 1 of 1: reference-count contention" in lines
        and "Nothing else passed the thresholds." in result.stdout
    )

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
    # The numbers are the machine's; the wording is the design's.
    assert re.fullmatch(
        r"  Cost        at least [\d.]+% of the threads' CPU time goes to dropping "
        r"references to it",
        lines[8],
    )
    assert re.fullmatch(
        r"              \([\d,]+ ticks per drop; [\d,]+ when uncontended on this machine\)",
        lines[9],
    )
    assert lines[10] == (
        f"  Touched at  r1_partial.py:{called}   SHARED()   8 threads   100% of samples   "
        "inside C: partial_vectorcall"
    )
    assert lines[11] == (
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


def test_r2_runs_as_it_is_and_reports() -> None:
    # At its own speed R2 waits for locks more than it fights over counters: a drop
    # costs about what an uncontended one does, so whether any object passes the cost
    # thresholds changes from run to run. The report is whole either way.
    result = stinter_run("--", sys.executable, str(BENCH / "r2_modern_di.py"), "shared", "0.5", "8")
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    assert "Samples dropped: 0." in paragraph(result.stdout)
    assert report.PINNED_ANY not in paragraph(result.stdout)


@only_3_15
def test_r2_pinned_names_the_singleton() -> None:
    # Pinned, R2 runs faster and its counters are what the threads meet on
    # (DESIGN.md §9), which is the one way to see its objects named as findings.
    result = stinter_run(
        "--pin", "--", sys.executable, str(BENCH / "r2_modern_di.py"), "shared", "0.5", "8"
    )
    assert result.returncode == 0, result.stderr
    assert report.PINNED_ANY in paragraph(result.stdout)
    # The singleton every thread resolves is named under the cache entry that holds it.
    # Which other objects pass the cost thresholds, and in what order, depends on how
    # many cores the machine has, so only the singleton's place is pinned.
    named = "Also hot    its .cache (__main__.Service object): same lines"
    needs_a_fight(named in result.stdout)
    assert "Finding 1 of " in result.stdout
    assert named in result.stdout
    assert "r2_modern_di.py:" in result.stdout


def test_min_share_raises_the_bar() -> None:
    result = stinter_run(
        "--min-share",
        "0.99",
        "--",
        sys.executable,
        str(BENCH / "r1_partial.py"),
        "shared",
        "0.5",
        "8",
    )
    assert result.returncode == 0, result.stderr
    # No object takes 99% of the CPU time, so R1's finding is no longer one.
    assert "Finding" not in result.stdout
    assert "2.0x uncontended cost, 99% of CPU time." in paragraph(result.stdout)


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


@only_3_15
@pytest.mark.parametrize("mode", ["--pin", "--no-pin"])
def test_what_outlives_the_run_is_named_however_it_is_pinned(mode: str) -> None:
    source = BENCH / "r1_partial.py"
    result = stinter_run(mode, "--", sys.executable, str(source), "shared", "0.5", "8")
    assert result.returncode == 0, result.stderr
    assert (report.PINNED_ANY in paragraph(result.stdout)) == (mode == "--pin")
    needs_a_fight("Finding 1 of 1: reference-count contention" in result.stdout)
    bound = line_of(source, "SHARED = functools.partial(f, 1)")
    assert f"  Held by     the global SHARED in r1_partial.py, set at line {bound}" in result.stdout
    assert (
        "  Also hot    its .args (tuple (1,)), .func (function f), .keywords (dict {}): same lines"
    ) in result.stdout


# R1's shared partial and the function it wraps, held by a function's local names:
# both are gone when the program ends.
BRIEF = """
import functools, threading

def main():
    def f(x):
        return x

    shared = functools.partial(f, 1)

    def work():
        for _ in range(400_000):
            shared()

    threads = [threading.Thread(target=work) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

main()
"""


@only_3_15
def test_what_the_program_drops_has_no_name_unless_it_was_pinned(tmp_path: Path) -> None:
    program = tmp_path / "brief.py"
    program.write_text(BRIEF)
    result = stinter_run("--no-pin", "--", sys.executable, str(program))
    assert result.returncode == 0, result.stderr
    assert "Finding" not in result.stdout
    needs_a_fight("No finding has a name:" in paragraph(result.stdout))
    assert "didn't outlive the run, so nothing was left to name." in paragraph(result.stdout)
    assert "--pin keeps such objects alive to be named" in paragraph(result.stdout)

    result = stinter_run("--pin", "--", sys.executable, str(program))
    assert result.returncode == 0, result.stderr
    assert report.PINNED_ANY in paragraph(result.stdout)
    needs_a_fight("Finding 1 of " in result.stdout)
    assert "  Object      functools.partial  functools.partial(<function main.<locals>.f>, 1)" in (
        result.stdout
    )
    assert "  Held by     no module global" in result.stdout


def test_pin_and_no_pin_together_are_refused() -> None:
    result = stinter_run("--pin", "--no-pin", "--", sys.executable, "-c", "pass")
    assert result.returncode == 2
    assert "not allowed with argument" in result.stderr
