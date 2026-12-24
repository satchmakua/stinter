"""The doctor's report and verdict, on interpreters described by hand."""

from dataclasses import replace
from typing import TYPE_CHECKING

from stinter._boot import Symbol
from stinter.doctor import diagnose, threads_line
from stinter.interpreter import DEBUG_REFUSAL, GIL_REFUSAL, Interpreter

if TYPE_CHECKING:
    from stinter._tap import Examination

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


def examination(**changed: object) -> Examination:
    """What the tap finds on a machine where everything is in order, with changes."""
    found: Examination = {
        "threads": 1,
        "problem": None,
        "patch": {
            "address": 0x7F00_1234_5678,
            "replaced": bytes.fromhex("4157415653"),
            "jump": bytes.fromhex("e9837afeff"),
            "page": 0x7F00_1233_0000,
        },
        "patch_refusal": None,
        "code_pages": "changeable",
        "code_pages_step": None,
        "code_pages_errno": None,
        "ticks_per_second": 2_596_191_099.5,
        "uncontended_cycles": 26,
        "timer_cycles": 26,
        "calibration_calls": 100_000,
        "inline_copies": [],
        "inline_functions": 12_345,
        "inline_unread": None,
    }
    found.update(changed)  # type: ignore[typeddict-item]
    return found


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


def test_a_debug_build_is_refused_and_told_which_build_to_use() -> None:
    debug = replace(SUPPORTED, ref_debug=True)
    diagnosis = diagnose(debug, [HOOK, IMMORTAL])
    assert not diagnosis.ready
    assert diagnosis.lines[-1] == f"Not ready. {DEBUG_REFUSAL}"
    assert "debug build" in "\n".join(diagnosis.lines[:4])


def test_the_report_shows_what_the_tap_worked_out() -> None:
    diagnosis = diagnose(SUPPORTED, [HOOK, IMMORTAL], examination())
    assert diagnosis.ready
    report = "\n".join(diagnosis.lines)
    assert "  Threads      1, which is what the patch needs" in report
    assert (
        "  Patch        41 57 41 56 53 at 0x7f0012345678 would become e9 83 7a fe ff,\n"
        "               a jump to a page at 0x7f0012330000. Worked out, not written."
    ) in report
    assert "  Code pages   may be changed here" in report
    assert (
        "  Timer        2.60 GHz; the timing alone costs 26 ticks, an uncontended drop 26"
    ) in report
    assert diagnosis.lines[-2] == ""
    assert diagnosis.lines[-1].startswith("Ready.")


def test_a_coarse_counter_shows_its_means_as_fractions_of_a_tick() -> None:
    coarse = examination(ticks_per_second=62_500_000.0, uncontended_cycles=0.41, timer_cycles=0.074)
    report = "\n".join(diagnose(SUPPORTED, [HOOK, IMMORTAL], coarse).lines)
    assert "0.06 GHz; the timing alone costs 0.074 ticks, an uncontended drop 0.41" in report


def test_a_second_thread_is_named_as_the_obstacle() -> None:
    diagnosis = diagnose(SUPPORTED, [HOOK, IMMORTAL], examination(threads=3), started=3)
    assert not diagnosis.ready
    assert "  Threads      3 running; the patch needs exactly 1" in diagnosis.lines
    assert diagnosis.lines[-1] == (
        "Not ready. 3 threads are already running, and the interpreter can only be "
        "patched while there is one. Something started them before Stinter did: a "
        "sitecustomize or a .pth file, most often."
    )


def test_a_thread_python_did_not_start_points_at_an_emulator() -> None:
    line, reason = threads_line(2, 1)
    assert line == "2 running; the patch needs exactly 1"
    assert reason is not None
    assert "Python started 1 of them; the other 1 is not Python's." in reason
    assert "qemu-user" in reason
    _, several = threads_line(4, 2)
    assert several is not None
    assert "the other 2 are not Python's" in several


def test_threads_that_cannot_be_counted_are_an_obstacle() -> None:
    line, reason = threads_line(None, 1)
    assert "/proc/self/task" in line
    assert reason is not None
    assert reason.startswith("The tap has to see that only one thread is running")


def test_an_entry_that_cannot_be_patched_says_which_instruction() -> None:
    refused = examination(
        patch=None,
        patch_refusal="the instruction at +0 is a return, which can't be moved",
    )
    diagnosis = diagnose(SUPPORTED, [HOOK, IMMORTAL], refused)
    assert not diagnosis.ready
    assert (
        "  Patch        can't be made: the instruction at +0 is a return, which can't be moved"
    ) in diagnosis.lines
    assert diagnosis.lines[-1] == (
        "Not ready. _Py_DecRefShared can't be patched: the instruction at +0 is a "
        "return, which can't be moved."
    )


def test_an_internal_that_moved_is_the_reason() -> None:
    moved = examination(
        problem="this interpreter doesn't export _PyRuntime",
        patch=None,
        code_pages="unknown",
        calibration_calls=0,
        inline_copies=None,
        inline_functions=0,
        inline_unread=None,
    )
    diagnosis = diagnose(SUPPORTED, [HOOK, IMMORTAL], moved)
    assert diagnosis.lines[-1] == "Not ready. This interpreter doesn't export _PyRuntime."
    report = "\n".join(diagnosis.lines)
    assert "Patch" not in report
    assert "Code pages" not in report
    assert "Timer" not in report
    assert "Inline drops" not in report


def test_a_system_that_forbids_changing_code_is_refused_in_plain_words() -> None:
    forbidden = examination(
        code_pages="refused",
        code_pages_step="executable again after writing to it",
        code_pages_errno=13,
    )
    diagnosis = diagnose(SUPPORTED, [HOOK, IMMORTAL], forbidden)
    assert not diagnosis.ready
    assert (
        "  Code pages   may not be changed here: making a copy of the function's page "
        "executable again after writing to it failed (errno 13)"
    ) in diagnosis.lines
    assert diagnosis.lines[-1] == (
        "Not ready. This system won't let a program change its own code: making a page "
        "of it executable again after writing to it failed (errno 13), so a security "
        "policy forbids it. Stinter has to write one jump into the interpreter to see "
        "its reference counts."
    )


def test_code_pages_that_could_not_be_tried_are_refused() -> None:
    diagnosis = diagnose(SUPPORTED, [HOOK, IMMORTAL], examination(code_pages="unknown"))
    assert not diagnosis.ready
    assert any(line.startswith("  Code pages   not tried") for line in diagnosis.lines)
    assert diagnosis.lines[-1] == (
        "Not ready. The interpreter's file can't be opened and mapped again, so changing "
        "its code can't be tried on a copy first, and Stinter won't change what it hasn't "
        "tried."
    )


def test_a_tap_that_would_not_look_is_the_reason() -> None:
    diagnosis = diagnose(SUPPORTED, [HOOK, IMMORTAL], refused="The tap won't look.")
    assert not diagnosis.ready
    assert diagnosis.lines[-1] == "Not ready. The tap won't look."


def test_the_interpreters_own_refusal_comes_before_anything_the_tap_found() -> None:
    gil = replace(SUPPORTED, free_threaded=False, gil_enabled=True)
    diagnosis = diagnose(gil, [HOOK, IMMORTAL], examination(threads=2))
    assert diagnosis.lines[-1] == f"Not ready. {GIL_REFUSAL}"


def test_a_forbidden_code_change_is_named_before_the_patch_it_also_stops() -> None:
    forbidden = examination(
        patch=None,
        patch_refusal="the system won't let a page of code be changed and run (errno 13); "
        "a security policy may forbid it",
        code_pages="refused",
        code_pages_step="executable again after writing to it",
        code_pages_errno=13,
    )
    diagnosis = diagnose(SUPPORTED, [HOOK, IMMORTAL], forbidden)
    assert diagnosis.lines[-1].startswith(
        "Not ready. This system won't let a program change its own code:"
    )
    assert any(line.startswith("  Patch        can't be made:") for line in diagnosis.lines)


def test_a_build_with_no_inline_copy_says_how_far_it_looked() -> None:
    diagnosis = diagnose(SUPPORTED, [HOOK, IMMORTAL], examination())
    assert "  Inline drops none found in the interpreter's 12,345 functions" in diagnosis.lines
    assert diagnosis.lines[-1] == "Ready. Everything the tap hooks is here."


def test_an_inline_copy_is_named_and_the_interpreter_is_still_ready() -> None:
    blind = examination(inline_copies=[("_TAIL_CALL_CALL_NON_PY_GENERAL", 1)])
    diagnosis = diagnose(SUPPORTED, [HOOK, IMMORTAL], blind)
    assert diagnosis.ready
    report = "\n".join(diagnosis.lines)
    assert (
        "  Inline drops 1 function drops shared references without calling "
        "_Py_DecRefShared:\n"
        "               _TAIL_CALL_CALL_NON_PY_GENERAL\n"
    ) in report
    assert diagnosis.lines[-1] == (
        "Ready. One blind spot: this build of the interpreter drops some shared "
        "references inline, in the function named above, where the tap can't see them. "
        "An object dropped only there is missed, and one dropped there some of the time "
        "is counted low."
    )


def test_several_inline_copies_are_listed_on_lines_that_fit() -> None:
    names = [(f"_TAIL_CALL_HANDLER_NUMBER_{number}", 1) for number in range(7)]
    diagnosis = diagnose(SUPPORTED, [HOOK, IMMORTAL], examination(inline_copies=names))
    report = "\n".join(diagnosis.lines)
    assert "  Inline drops 7 functions drop shared references without calling" in report
    assert all(name in report for name, _ in names)
    assert all(len(line) <= 88 for line in diagnosis.lines[:-1])
    assert "in the functions named above" in diagnosis.lines[-1]


def test_a_file_that_could_not_be_read_is_said_and_is_no_obstacle() -> None:
    unread = examination(
        inline_copies=None,
        inline_functions=0,
        inline_unread="the interpreter's file names none of its functions",
    )
    diagnosis = diagnose(SUPPORTED, [HOOK, IMMORTAL], unread)
    assert diagnosis.ready
    assert (
        "  Inline drops not looked for: the interpreter's file names none of its functions"
    ) in diagnosis.lines
    assert diagnosis.lines[-1] == "Ready. Everything the tap hooks is here."


def test_an_obstacle_is_said_instead_of_the_blind_spot() -> None:
    both = examination(threads=2, inline_copies=[("_TAIL_CALL_CALL_NON_PY_GENERAL", 1)])
    diagnosis = diagnose(SUPPORTED, [HOOK, IMMORTAL], both, started=2)
    assert diagnosis.lines[-1].startswith("Not ready. 2 threads are already running")
