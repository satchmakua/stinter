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


def test_doctor_exit_status_matches_its_verdict() -> None:
    result = stinter("doctor")
    last = result.stdout.rstrip().splitlines()[-1]
    assert (result.returncode, last.split(".")[0]) in {(0, "Ready"), (1, "Not ready")}
