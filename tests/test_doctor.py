"""The doctor's report and verdict, on interpreters described by hand."""

from dataclasses import replace

from stinter._boot import Symbol
from stinter.doctor import diagnose
from stinter.interpreter import GIL_REFUSAL, Interpreter

SUPPORTED = Interpreter(
    implementation="CPython",
    version=(3, 15),
    version_text="3.15.2",
    free_threaded=True,
    gil_enabled=False,
    system="Linux",
    machine="x86_64",
)
HOOK = Symbol("_Py_DecRefShared", 0x7F00_1234_5678, bytes.fromhex("488b4710488d4f10"))
IMMORTAL = Symbol("_Py_SetImmortal", 0x7F00_1234_9000, bytes.fromhex("f30f1efa"))
MISSING = Symbol("_Py_SetImmortal", None, None)


def test_supported_interpreter_with_every_symbol_is_ready() -> None:
    diagnosis = diagnose(SUPPORTED, [HOOK, IMMORTAL])
    assert diagnosis.ready
    assert diagnosis.lines[-1].startswith("Ready.")


def test_report_shows_each_symbol_with_its_address_and_first_bytes() -> None:
    report = "\n".join(diagnose(SUPPORTED, [HOOK, IMMORTAL]).lines)
    assert "CPython 3.15.2, free-threaded, GIL off" in report
    assert "Linux x86_64" in report
    assert "_Py_DecRefShared at 0x7f0012345678" in report
    assert "starts 48 8b 47 10 48 8d 4f 10" in report
    assert "_Py_SetImmortal at 0x7f0012349000" in report


def test_missing_symbol_is_not_ready_and_is_named() -> None:
    diagnosis = diagnose(SUPPORTED, [HOOK, MISSING])
    assert not diagnosis.ready
    assert "_Py_SetImmortal: not exported" in "\n".join(diagnosis.lines)
    assert diagnosis.lines[-1].startswith("Not ready.")
    assert "_Py_SetImmortal" in diagnosis.lines[-1]


def test_gil_build_is_refused_with_the_gil_wording_even_when_symbols_are_missing() -> None:
    gil = replace(SUPPORTED, free_threaded=False, gil_enabled=True)
    diagnosis = diagnose(gil, [Symbol("_Py_DecRefShared", None, None), MISSING])
    assert not diagnosis.ready
    assert diagnosis.lines[-1] == f"Not ready. {GIL_REFUSAL}"
