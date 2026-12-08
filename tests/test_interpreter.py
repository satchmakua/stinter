"""Which interpreters Stinter agrees to profile, and what it tells the rest."""

from dataclasses import replace

import pytest

from stinter.interpreter import DEBUG_REFUSAL, GIL_REFUSAL, Interpreter, current, refusal

SUPPORTED = Interpreter(
    implementation="CPython",
    version=(3, 15),
    version_text="3.15.2",
    free_threaded=True,
    gil_enabled=False,
    system="Linux",
    machine="x86_64",
)


@pytest.mark.parametrize(
    "interpreter",
    [
        SUPPORTED,
        replace(SUPPORTED, version=(3, 14), version_text="3.14.10"),
        replace(SUPPORTED, machine="aarch64"),
    ],
)
def test_supported_interpreters_are_not_refused(interpreter: Interpreter) -> None:
    assert refusal(interpreter) is None


@pytest.mark.parametrize(
    "interpreter",
    [
        replace(SUPPORTED, free_threaded=False, gil_enabled=True),
        replace(SUPPORTED, gil_enabled=True),
    ],
)
def test_gil_gets_the_design_wording(interpreter: Interpreter) -> None:
    assert refusal(interpreter) == GIL_REFUSAL


def test_gil_wording_names_the_builds_to_use() -> None:
    assert "python3.14t or python3.15t" in GIL_REFUSAL


@pytest.mark.parametrize(
    ("interpreter", "mentions"),
    [
        (replace(SUPPORTED, implementation="PyPy"), "PyPy"),
        (replace(SUPPORTED, version=(3, 16), version_text="3.16.0a3"), "3.16.0a3"),
        (replace(SUPPORTED, system="Windows", machine="AMD64"), "WSL2"),
        (replace(SUPPORTED, machine="riscv64"), "riscv64"),
        (replace(SUPPORTED, system="Darwin", machine="arm64"), "Darwin on arm64"),
    ],
)
def test_other_refusals_say_what_is_wrong(interpreter: Interpreter, mentions: str) -> None:
    reason = refusal(interpreter)
    assert reason is not None
    assert mentions in reason


def test_a_gil_build_of_another_python_is_told_about_the_gil_first() -> None:
    old = replace(SUPPORTED, version=(3, 16), free_threaded=False, gil_enabled=True)
    assert refusal(old) == GIL_REFUSAL


def test_describe_reads_as_one_line() -> None:
    assert SUPPORTED.describe() == "CPython 3.15.2, free-threaded, GIL off"
    gil = replace(SUPPORTED, free_threaded=False, gil_enabled=True)
    assert gil.describe() == "CPython 3.15.2, GIL build, GIL on"


def test_current_describes_the_interpreter_running_the_tests() -> None:
    interpreter = current()
    assert interpreter.implementation == "CPython"
    assert interpreter.version_text.startswith(f"{interpreter.version[0]}.{interpreter.version[1]}")


def test_a_debug_build_is_refused_after_everything_more_basic() -> None:
    debug = replace(SUPPORTED, ref_debug=True)
    assert refusal(debug) == DEBUG_REFUSAL
    assert "_Py_DecRefSharedDebug" in DEBUG_REFUSAL
    assert "debug build" in debug.describe()
    # A debug build with the GIL is told about the GIL: that is the first thing to fix.
    assert refusal(replace(debug, free_threaded=False, gil_enabled=True)) == GIL_REFUSAL
