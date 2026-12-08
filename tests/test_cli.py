"""The command line and the tap, end to end, on the interpreter running the tests."""

import subprocess
import sys

import pytest

from stinter import __version__
from stinter._boot import ENTRY_BYTES, HOOK_TARGET, IMMORTALIZER, probe
from stinter.interpreter import current, refusal

needs_supported_interpreter = pytest.mark.skipif(
    refusal(current()) is not None,
    reason="needs free-threaded CPython 3.14 or 3.15 on Linux with the GIL off",
)


def stinter(*arguments: str) -> subprocess.CompletedProcess[str]:
    """Run ``python -m stinter`` with this interpreter and capture what it prints."""
    return subprocess.run(
        [sys.executable, "-m", "stinter", *arguments],
        capture_output=True,
        text=True,
        check=False,
    )


def test_version_flag_prints_the_installed_version() -> None:
    result = stinter("--version")
    assert result.returncode == 0
    assert result.stdout.strip() == f"Stinter {__version__}"


def test_no_command_is_a_usage_error() -> None:
    result = stinter()
    assert result.returncode == 2
    assert "<command>" in result.stderr


def test_tap_finds_no_symbol_that_does_not_exist() -> None:
    symbol = probe("stinter_no_such_symbol")
    assert not symbol.found
    assert symbol.address is None
    assert symbol.entry is None


@needs_supported_interpreter
@pytest.mark.parametrize("name", [HOOK_TARGET, IMMORTALIZER])
def test_tap_finds_the_functions_stinter_needs(name: str) -> None:
    symbol = probe(name)
    assert symbol.found
    assert symbol.entry is not None
    assert 0 < len(symbol.entry) <= ENTRY_BYTES


@needs_supported_interpreter
def test_doctor_is_ready_on_a_supported_interpreter() -> None:
    result = stinter("doctor")
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"{HOOK_TARGET} at 0x" in result.stdout
    assert f"{IMMORTALIZER} at 0x" in result.stdout
    assert result.stdout.rstrip().splitlines()[-1].startswith("Ready.")


@needs_supported_interpreter
def test_doctor_works_the_patch_out_and_leaves_the_interpreter_as_it_was() -> None:
    before = probe(HOOK_TARGET).entry
    result = stinter("doctor")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "  Threads      1, which is what the patch needs" in result.stdout
    assert "Worked out, not written." in result.stdout
    assert "  Code pages   may be changed here" in result.stdout
    assert " GHz; the timing alone costs " in result.stdout
    # And asking in this process changes nothing either: the function still starts
    # with its own bytes, and can be asked about twice.
    from stinter import _boot

    first = _boot.examine()
    assert first["patch"] is not None
    assert before is not None
    offset = first["patch"]["address"] - (probe(HOOK_TARGET).address or 0)
    replaced = first["patch"]["replaced"]
    assert before[offset : offset + len(replaced)] == replaced
    assert _boot.examine()["patch"] is not None
    assert probe(HOOK_TARGET).entry == before


@needs_supported_interpreter
def test_a_dry_run_checks_everything_and_starts_nothing() -> None:
    result = stinter("run", "--dry-run", "--", sys.executable, "-c", "print('it ' + 'ran')")
    assert result.returncode == 0, result.stdout + result.stderr
    # The command is quoted back, so what it would print is spelled apart in it.
    assert "it ran" not in result.stdout
    assert "Worked out, not written." in result.stdout
    last = result.stdout.rstrip().splitlines()[-1]
    assert last.startswith("Dry run: nothing was patched, and ")
    assert last.endswith(" was not started.")


def python(code: str) -> subprocess.CompletedProcess[str]:
    """Run a few lines of Python with this interpreter and capture what they print."""
    return subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)


@needs_supported_interpreter
def test_doctor_names_a_thread_that_was_started_first() -> None:
    result = python(
        "import threading, time\n"
        "threading.Thread(target=time.sleep, args=(30,), daemon=True).start()\n"
        "from stinter import doctor\n"
        "raise SystemExit(doctor.run())\n"
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "  Threads      2 running; the patch needs exactly 1" in result.stdout
    last = result.stdout.rstrip().splitlines()[-1]
    assert last.startswith("Not ready. 2 threads are already running")
    assert "sitecustomize" in last


FORBID_NEW_CODE = (
    "import ctypes, sys\n"
    "PR_SET_MDWE, PR_MDWE_REFUSE_EXEC_GAIN = 65, 1\n"
    "if ctypes.CDLL(None).prctl(PR_SET_MDWE, PR_MDWE_REFUSE_EXEC_GAIN, 0, 0, 0):\n"
    "    raise SystemExit(77)\n"
)
"""Turns on the kernel's own rule that no memory may become executable, for the rest of
the process (Linux 6.3). Exits 77 where the kernel has no such rule to turn on."""


@needs_supported_interpreter
def test_doctor_says_so_on_a_system_that_forbids_changing_code() -> None:
    result = python(
        FORBID_NEW_CODE + "from stinter import doctor\nraise SystemExit(doctor.run())\n"
    )
    if result.returncode == 77:
        pytest.skip("this kernel can't forbid executable memory (no PR_SET_MDWE)")
    assert result.returncode == 1, result.stdout + result.stderr
    assert "  Code pages   may not be changed here" in result.stdout
    last = result.stdout.rstrip().splitlines()[-1]
    assert last.startswith("Not ready. This system won't let a program change its own code")
    assert "a security policy forbids it" in last


@needs_supported_interpreter
def test_run_refuses_to_patch_there_and_the_program_still_runs() -> None:
    result = python(
        FORBID_NEW_CODE
        + "import runpy\n"
        + "sys.argv = ['stinter', 'run', '--', sys.executable, '-c', 'print(6 * 7)']\n"
        + "runpy.run_module('stinter', run_name='__main__')\n"
    )
    if result.returncode == 77:
        pytest.skip("this kernel can't forbid executable memory (no PR_SET_MDWE)")
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "42"
    assert "Not profiling. This system won't let a program change its own code" in result.stderr
    assert "The program runs as it would without Stinter." in result.stderr


def test_doctor_exit_status_matches_its_verdict() -> None:
    result = stinter("doctor")
    last = result.stdout.rstrip().splitlines()[-1]
    assert (result.returncode, last.split(".")[0]) in {(0, "Ready"), (1, "Not ready")}
