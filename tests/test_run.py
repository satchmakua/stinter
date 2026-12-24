"""`stinter run`, end to end: the real module in a subprocess, on the reproducers."""

import json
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
FTSCALINGBENCH = BENCH / "vendor" / "ftscalingbench.py"
# CPython's own scaling benchmarks are controls, but for those that don't scale on this
# interpreter, which are findings (bench/README.md). deepcopy's threads fight over
# copy._atomic_types; on 3.14 four more don't scale, fixed in 3.15.
NOT_A_CONTROL = {"deepcopy"} | (
    {"descriptor", "enum_attr", "instantiate_namedtuple", "instantiate_typing_namedtuple"}
    if sys.version_info < (3, 15)
    else set()
)

pytestmark = pytest.mark.skipif(
    refusal(current()) is not None,
    reason="needs free-threaded CPython 3.14 or 3.15 on Linux, x86-64 or aarch64, GIL off",
)
only_3_15 = pytest.mark.skipif(
    sys.version_info < (3, 15),
    reason="the tap sees R1 on 3.15; on 3.14's x86-64 build R1's drops are inline, unseen",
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


def stinter_report(*arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "stinter", "report", *arguments],
        capture_output=True,
        text=True,
        check=False,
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
        r"              \([\d,.]+ ticks per drop on average; [\d,.]+ when uncontended on this machine\)",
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


def scaling_benchmarks() -> list[str]:
    listed = subprocess.run(
        [sys.executable, str(FTSCALINGBENCH), "--baseline-only", "--scale", "1"],
        capture_output=True,
        text=True,
        check=True,
    )
    names = [line.split()[0] for line in listed.stdout.splitlines() if line.strip()]
    return [name for name in names if name not in NOT_A_CONTROL]


@pytest.mark.parametrize(
    "program",
    [
        [str(BENCH / "local_compute.py"), "local", "0.5", "8"],
        [str(FTSCALINGBENCH), "-t", "8", "--scale", "30", "<scaling>"],
    ],
    ids=["local_compute", "ftscalingbench"],
)
def test_the_controls_are_no_finding(program: list[str]) -> None:
    if program[-1] == "<scaling>":
        program = [*program[:-1], *scaling_benchmarks()]
    result = stinter_run("--", sys.executable, *program)
    assert result.returncode == 0, result.stderr
    assert "Finding" not in result.stdout
    assert report.NOTHING_FOUND in paragraph(result.stdout)


def test_r2_runs_as_it_is_and_reports() -> None:
    # At its own speed R2 waits for locks more than it fights over counters: a drop
    # costs about what an uncontended one does, so whether any object passes the cost
    # thresholds changes from run to run. The report is whole either way.
    result = stinter_run("--", sys.executable, str(BENCH / "r2_modern_di.py"), "shared", "0.5", "8")
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    assert "Samples dropped: 0." in paragraph(result.stdout)
    assert report.PINNED_ANY not in paragraph(result.stdout)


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
    assert "1.5x uncontended cost, 99% of CPU time." in paragraph(result.stdout)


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


def test_a_negative_rate_is_refused_like_any_other_out_of_range() -> None:
    result = stinter_run("--rate", "-1", "--", sys.executable, "-c", "print('ran')")
    assert result.returncode == 0
    assert result.stdout == "ran\n"
    assert "The sampling rate must be between 1 and 1000000, not -1." in result.stderr


def test_a_dry_run_says_when_the_rate_would_be_refused() -> None:
    result = stinter_run("--dry-run", "--rate", "0", "--", sys.executable, "-c", "print('ran')")
    assert result.returncode == 1
    assert "The sampling rate must be between 1 and 1000000, not 0." in result.stdout
    assert "ran\n" not in result.stdout.splitlines(keepends=True)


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


def test_a_saved_report_prints_again_as_the_run_printed_it(tmp_path: Path) -> None:
    saved = tmp_path / "r1.json"
    source = BENCH / "r1_partial.py"
    result = stinter_run(
        "--out", str(saved), "--", sys.executable, str(source), "shared", "0.5", "8"
    )
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    # The program's line, a blank line, then the report: whatever this machine found.
    program, blank, printed = result.stdout.split("\n", 2)
    assert program.startswith("calls/s=")
    assert blank == ""

    again = stinter_report(str(saved))
    assert (again.returncode, again.stderr) == (0, "")
    assert again.stdout == printed

    written = json.loads(saved.read_text())
    assert written["format"] == "stinter.report/1"
    assert written["run"]["command"] == [sys.executable, str(source), "shared", "0.5", "8"]
    assert written["run"]["python"] == platform.python_version()
    assert written["run"]["machine"] == platform.machine()
    assert written["run"]["cpus"] == os.process_cpu_count()
    assert written["calibration"]["uncontended_cycles"] > 0
    assert written["thresholds"]["min_samples"] == 200

    # --all lists exactly the objects the closing counted.
    counted = {
        "shared but uncontended object": len(written["uncontended"]),
        "short-lived object": len(written["short_lived"]),
    }
    closing = paragraph(printed)
    for noun, count in counted.items():
        assert (f"{report.plural(count, noun)} " in closing) == (count > 0)
    assert (report.LISTED_WITH_ALL in closing) == any(counted.values())
    listed = stinter_report(str(saved), "--all")
    assert (listed.returncode, listed.stderr) == (0, "")
    assert listed.stdout.count("\nShared but uncontended ") == len(written["uncontended"])
    assert listed.stdout.count("\nShort-lived ") == len(written["short_lived"])
    assert report.LISTED_WITH_ALL not in paragraph(listed.stdout)
    assert stinter_report(str(saved), "--json").stdout == json.dumps(written, indent=2) + "\n"

    if sys.version_info < (3, 15):
        return
    needs_a_fight(len(written["findings"]) == 1)
    (found,) = written["findings"]
    assert found["type"] == "functools.partial"
    assert found["holders"][0]["name"] == "SHARED"
    assert found["origin"] == {
        "how": "bound",
        "file": str(source),
        "line": line_of(source, "SHARED = functools.partial(f, 1)"),
    }
    assert [field["attribute"] for field in found["related"]] == ["args", "func", "keywords"]
    assert found["lines"][0]["c_caller"] == "partial_vectorcall"
    assert found["fixes"] == ["copy-per-thread", "thread-local-handle", "borrowed-reference"]
    assert found["try"] == (
        f"{sys.executable} -m stinter try --immortal r1_partial:SHARED "
        f"-- {sys.executable} {source} shared 0.5 {{threads}}"
    )


def test_run_all_lists_what_report_all_lists(tmp_path: Path) -> None:
    saved = tmp_path / "r2.json"
    # R2 shares a good many objects, some of which cost nothing to share.
    result = stinter_run(
        "--all",
        "--out",
        str(saved),
        "--",
        sys.executable,
        str(BENCH / "r2_modern_di.py"),
        "shared",
        "0.5",
        "8",
    )
    assert result.returncode == 0, result.stderr
    printed = result.stdout.split("\n", 2)[2]
    assert stinter_report(str(saved), "--all").stdout == printed
    written = json.loads(saved.read_text())
    # How many of them cost nothing is the machine's to say: a few as a rule, and now
    # and then none where everything runs slowly, as under an emulator.
    listed = len(written["uncontended"])
    if listed:
        assert f"\nShared but uncontended 1 of {listed}\n" in printed
        assert "  Short of    " in printed
        assert report.LISTED_ABOVE in paragraph(printed)
    else:
        assert "\nShared but uncontended" not in printed


def test_a_report_that_cannot_be_saved_is_refused_before_the_program_runs(tmp_path: Path) -> None:
    result = stinter_run(
        "--out",
        str(tmp_path / "no" / "such" / "r.json"),
        "--",
        sys.executable,
        "-c",
        "print('ran')",
    )
    assert result.returncode == 2
    assert result.stdout == ""
    assert result.stderr.strip().endswith("r.json: that folder isn't there.")
    assert result.stderr.startswith("Can't save the report as ")


def test_a_report_that_cannot_be_written_is_said_and_fails_the_run(tmp_path: Path) -> None:
    # The folder is there, so the run starts; the name is a folder, so the write fails.
    result = stinter_run("--out", str(tmp_path), "--", sys.executable, "-c", "print('ran')")
    assert result.returncode == 1
    assert result.stdout.startswith("ran\n")
    assert "shared decrements sampled" in result.stdout
    assert result.stderr == f"Couldn't save the report as {tmp_path}: Is a directory.\n"


def test_no_report_is_saved_when_the_program_ran_unprofiled(tmp_path: Path) -> None:
    saved = tmp_path / "none.json"
    result = stinter_run(
        "--rate", "0", "--out", str(saved), "--", sys.executable, "-c", "print('ran')"
    )
    assert result.returncode == 0
    assert result.stdout == "ran\n"
    assert not saved.exists()


def test_the_report_is_saved_where_it_was_asked_wherever_the_program_goes(tmp_path: Path) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "stinter",
            "run",
            "--out",
            "kept.json",
            "--",
            sys.executable,
            "-c",
            f"import os; os.chdir({str(elsewhere)!r})",
        ],
        capture_output=True,
        text=True,
        check=False,
        cwd=tmp_path,
    )
    assert (result.returncode, result.stderr) == (0, "")
    assert json.loads((tmp_path / "kept.json").read_text())["format"] == "stinter.report/1"
    assert not (elsewhere / "kept.json").exists()


def test_r3_names_the_query_point_and_the_line_that_hands_it_over() -> None:
    source = BENCH / "r3_nearest.py"
    result = stinter_run(
        "--all", "--", sys.executable, str(source), "shared", "8", "--points", "1000000"
    )
    assert result.returncode == 0, result.stderr
    text = result.stdout
    # Its three floats are what the threads fight over; with --all the list is shown
    # whether or not this machine's cores make them pass the cost thresholds.
    assert re.search(r"^  Object      list  \[0\.\d+, 0\.\d+, 0\.\d+", text, re.MULTILINE)
    bound = line_of(source, "query_point = [draw(), draw(), draw()]")
    assert f"  Held by     the global query_point in r3_nearest.py, set at line {bound}" in text
    handed = line_of(source, "t = threading.Thread(")
    assert (
        f"  Handed to   threads at r3_nearest.py:{handed} as query_point: threading.Thread(" in text
    )
    assert re.search(r"its \[0\] \(float 0\.\d+\), \[1\] \(float 0\.\d+\), \[2\]", paragraph(text))


# Each thread makes and drops a bound method of the shared dict, which holds a reference to
# it. On 3.14.10 a plain copy from one local to another (`held = cache`) reaches no shared
# decrement the tap sees, so the programs fight this way on both interpreters.
CLASSY = """\
import threading


class Config:
    CACHE = {"key": 1}


def work():
    cache = Config.CACHE
    for _ in range(3_000_000):
        held = cache.get


threads = [threading.Thread(target=work) for _ in range(4)]
for thread in threads:
    thread.start()
for thread in threads:
    thread.join()
"""

BOXED = """\
import threading


class Box:
    def __init__(self):
        self.table = {"key": 1}


SHARED = Box()


def work():
    table = SHARED.table
    for _ in range(3_000_000):
        held = table.get


threads = [threading.Thread(target=work) for _ in range(4)]
for thread in threads:
    thread.start()
for thread in threads:
    thread.join()
"""


@pytest.mark.parametrize(
    ("source", "held"),
    [
        (CLASSY, "  Held by     the class attribute Config.CACHE in program.py, set at line 5"),
        (
            BOXED,
            "  Held by     the attribute SHARED.table in program.py (SHARED is set at line 9)",
        ),
    ],
)
def test_an_object_reached_through_an_attribute_is_named_by_it(
    tmp_path: Path, source: str, held: str
) -> None:
    program = tmp_path / "program.py"
    program.write_text(source)
    result = stinter_run("--all", "--", sys.executable, str(program))
    assert result.returncode == 0, result.stderr
    assert held in result.stdout


REGISTERED = """\
import threading

REGISTRY = {}


def build():
    return {"key": 1}


def work():
    item = REGISTRY["main"]
    for _ in range(500_000):
        held = item.get


REGISTRY["main"] = build()
threads = [threading.Thread(target=work) for _ in range(8)]
for thread in threads:
    thread.start()
for thread in threads:
    thread.join()
"""


def test_origins_finds_where_a_finding_was_created(tmp_path: Path) -> None:
    program = tmp_path / "program.py"
    program.write_text(REGISTERED)
    held = "  Held by     the item REGISTRY['main'] in program.py (REGISTRY is set at line 3)"
    first = stinter_run("--", sys.executable, str(program))
    assert first.returncode == 0, first.stderr
    needs_a_fight("Finding 1 of 1" in first.stdout)
    assert held in first.stdout
    assert "  Created at  not recorded; rerun with --origins" in first.stdout

    again = stinter_run("--origins", "--", sys.executable, str(program))
    assert again.returncode == 0, again.stderr
    # A second run is a second measurement: on two processors it can miss the cost bar
    # the first one cleared, and then there is no finding to look the origin up for.
    needs_a_fight("Finding 1 of 1" in again.stdout)
    assert "Running the program again with tracemalloc on, for --origins." in again.stderr
    assert held in again.stdout
    assert "  Created at  program.py:7" in again.stdout


def test_origins_does_not_run_again_for_a_finding_its_binding_line_places(
    tmp_path: Path,
) -> None:
    program = tmp_path / "program.py"
    program.write_text(CLASSY)
    result = stinter_run("--origins", "--", sys.executable, str(program))
    assert result.returncode == 0, result.stderr
    needs_a_fight("Finding 1 of 1" in result.stdout)
    assert "set at line 5" in result.stdout
    assert "Created at" not in result.stdout
    assert "Running the program again" not in result.stderr
