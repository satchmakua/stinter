"""Working out what a command would have this interpreter run, and running it."""

import subprocess
import sys
import threading
from pathlib import Path

import pytest

from stinter import _boot
from stinter._boot import Program

PYTHON = "/opt/py/bin/python3.15t"
FOUND = {
    "python": "/venv/bin/python",
    "python3.15t": PYTHON,
    "/venv/bin/python": "/venv/bin/python",
    "python3.12": "/usr/bin/python3.12",
    "ls": "/usr/bin/ls",
    "tool": "/venv/bin/tool",
    "other-tool": "/usr/bin/other-tool",
}
REAL = {"/venv/bin/python": PYTHON}
SHEBANGS = {"/venv/bin/tool": "/venv/bin/python", "/usr/bin/other-tool": "python3.12"}


def plan(*command: str) -> Program:
    return _boot.plan(
        command,
        "/venv/bin/python",
        find=FOUND.get,
        real=lambda path: REAL.get(path, path),
        shebang=SHEBANGS.get,
    )


@pytest.mark.parametrize(
    ("command", "program"),
    [
        (("python", "app.py"), Program("script", "app.py", ())),
        (("python3.15t", "app.py", "shared", "2"), Program("script", "app.py", ("shared", "2"))),
        (("/venv/bin/python", "-m", "pkg.tool", "-v"), Program("module", "pkg.tool", ("-v",))),
        (("python", "-c", "print(1)", "a"), Program("code", "print(1)", ("a",))),
        # A script whose first line names this interpreter.
        (("tool", "--fast"), Program("script", "/venv/bin/tool", ("--fast",))),
        # A Python file on its own.
        (("app.py", "x"), Program("script", "app.py", ("x",))),
    ],
)
def test_plan_reads_commands_that_start_this_interpreter(
    command: tuple[str, ...], program: Program
) -> None:
    assert plan(*command) == program


@pytest.mark.parametrize(
    ("command", "says"),
    [
        ((), "Give the command to run after --"),
        (("python",), "python alone would start a prompt"),
        (("python", "-m"), "-m needs something to run after it."),
        (("python", "-X", "dev", "app.py"), "its option -X can't be applied now"),
        (("python3.12", "app.py"), "python3.12 starts something else"),
        (("ls", "-l"), "ls starts something else"),
        (("other-tool",), "other-tool starts something else"),
        (("nowhere",), "nowhere isn't a program I can find"),
    ],
)
def test_plan_refuses_what_it_cannot_run_here(command: tuple[str, ...], says: str) -> None:
    with pytest.raises(_boot.CommandRefused, match=says):
        plan(*command)


@pytest.mark.parametrize(
    ("first_line", "interpreter"),
    [
        ("#!/usr/bin/python3.15t\n", "/usr/bin/python3.15t"),
        ("#!/usr/bin/env python3.15t\n", "python3.15t"),
        ("#!/usr/bin/env -S PYTHON_GIL=0 python3.15t -X dev\n", "python3.15t"),
        ("#! /opt/py/bin/python -u\n", "/opt/py/bin/python"),
        ("import os\n", None),
        ("#!\n", None),
    ],
)
def test_shebang_interpreter(tmp_path: Path, first_line: str, interpreter: str | None) -> None:
    script = tmp_path / "script"
    script.write_text(first_line + "print('hello')\n")
    assert _boot.shebang_interpreter(str(script)) == interpreter


def test_shebang_of_a_missing_file_is_none(tmp_path: Path) -> None:
    assert _boot.shebang_interpreter(str(tmp_path / "missing")) is None


# Runs a program through `execute` in a fresh interpreter and prints what came back.
EXECUTE = """
import sys
from stinter import _boot
status, main = _boot.execute(_boot.Program(sys.argv[1], sys.argv[2], tuple(sys.argv[3:])))
print("status", status, "main", sys.modules["__main__"] is main, sorted(
    name for name in vars(main) if not name.startswith("__")))
"""


def execute(kind: str, target: str, *arguments: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", EXECUTE, kind, target, *arguments],
        capture_output=True,
        text=True,
        check=False,
        cwd=cwd,
    )


CONSTANTS = """\
import sys
immortal = getattr(sys, "_is_immortal", lambda thing: None)
def f():
    return 1.01, (1, 2)
print([immortal(constant) for constant in f.__code__.co_consts if constant is not None])
"""


def test_a_program_s_constants_are_as_immortal_as_the_interpreter_makes_them(
    tmp_path: Path,
) -> None:
    # On a free-threaded build `compile()` of text keeps constants mortal and the
    # interpreter's own compile of a script doesn't; on 3.14 the difference made a
    # program's threads fight over its float literals.
    script = tmp_path / "constants.py"
    script.write_text(CONSTANTS)
    plain = subprocess.run(
        [sys.executable, str(script)], capture_output=True, text=True, check=True
    ).stdout.splitlines()[0]
    assert execute("script", str(script), cwd=tmp_path).stdout.splitlines()[0] == plain
    code = subprocess.run(
        [sys.executable, "-c", CONSTANTS], capture_output=True, text=True, check=True
    ).stdout.splitlines()[0]
    assert execute("code", CONSTANTS, cwd=tmp_path).stdout.splitlines()[0] == code


def test_execute_runs_a_script_as_main_and_keeps_its_globals(tmp_path: Path) -> None:
    (tmp_path / "helper.py").write_text("VALUE = 41\n")
    script = tmp_path / "program.py"
    script.write_text(
        "import sys, threading\n"
        "import helper\n"
        "KEPT = helper.VALUE + 1\n"
        "def late():\n"
        "    import time; time.sleep(0.2); print('thread done')\n"
        "threading.Thread(target=late).start()\n"
        "print(__name__, sys.argv, KEPT, __file__ == sys.argv[0])\n"
    )
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    result = execute("script", str(script), "a", "b", cwd=elsewhere)
    assert result.returncode == 0, result.stderr
    # The script imports its neighbour, sees its own arguments, and its thread is waited
    # for before the run counts as over.
    assert result.stdout.splitlines() == [
        f"__main__ ['{script}', 'a', 'b'] 42 True",
        "thread done",
        "status 0 main True ['KEPT', 'helper', 'late', 'sys', 'threading']",
    ]


@pytest.mark.parametrize(
    ("body", "status", "stderr_has"),
    [
        ("import sys; sys.exit(3)", 3, ""),
        ("import sys; sys.exit('went wrong')", 1, "went wrong"),
        ("raise SystemExit", 0, ""),
        ("raise ValueError('boom')", 1, "ValueError: boom"),
        ("raise KeyboardInterrupt", 130, ""),
        ("def broken(:\n", 1, "SyntaxError"),
    ],
)
def test_execute_reports_how_the_program_ended(
    tmp_path: Path, body: str, status: int, stderr_has: str
) -> None:
    script = tmp_path / "program.py"
    script.write_text(body + "\n")
    result = execute("script", str(script), cwd=tmp_path)
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines()[-1].startswith(f"status {status} main ")
    assert stderr_has in result.stderr


def test_execute_runs_modules_packages_and_code(tmp_path: Path) -> None:
    package = tmp_path / "pkg"
    package.mkdir()
    (package / "__init__.py").write_text("")
    (package / "__main__.py").write_text(
        "import sys\nprint('package', __name__, __package__, sys.argv[1:])\n"
    )
    (tmp_path / "single.py").write_text("import sys\nprint('module', __name__, sys.argv[1:])\n")

    result = execute("module", "pkg", "x", cwd=tmp_path)
    assert result.stdout.splitlines()[0] == "package __main__ pkg ['x']"
    result = execute("module", "single", "y", cwd=tmp_path)
    assert result.stdout.splitlines()[0] == "module __main__ ['y']"
    result = execute("code", "import sys; print('code', __name__, sys.argv)", "z", cwd=tmp_path)
    assert result.stdout.splitlines()[0] == "code __main__ ['-c', 'z']"

    # A program sees the builtins as the interpreter gives them to ``__main__``: the
    # module, not its dict. CPython's ftscalingbench decides what to run by that.
    script = tmp_path / "sees.py"
    script.write_text("import builtins\nprint(__builtins__ is builtins)\n")
    result = execute("script", str(script), cwd=tmp_path)
    assert result.stdout.splitlines()[0] == "True"

    result = execute("module", "no_such_module_here", cwd=tmp_path)
    assert "No module named no_such_module_here that can be run." in result.stderr
    assert result.stdout.splitlines()[-1].startswith("status 1 ")
    result = execute("script", str(tmp_path / "missing.py"), cwd=tmp_path)
    assert "FileNotFoundError" in result.stderr
    assert result.stdout.splitlines()[-1].startswith("status 1 ")


def test_starts_this_interpreter_follows_links() -> None:
    def starts(name: str | None) -> bool:
        return _boot.starts_this_interpreter(
            name, "/venv/bin/python", find=FOUND.get, real=lambda path: REAL.get(path, path)
        )

    assert starts("python")
    assert starts("python3.15t")
    assert not starts("python3.12")
    assert not starts("no-such-program")
    assert not starts(None)


def test_before_first_thread_acts_once_and_takes_itself_off() -> None:
    original = threading.Thread.start
    seen: list[int] = []
    _boot.before_first_thread(lambda: seen.append(threading.active_count()))
    try:
        assert threading.Thread.start is not original
        for _ in range(2):
            worker = threading.Thread(target=len, args=((),))
            worker.start()
            worker.join()
    finally:
        still_wrapped = threading.Thread.start is not original
        type.__setattr__(threading.Thread, "start", original)
    assert not still_wrapped
    # Once, and before the thread it was waiting for existed.
    assert seen == [1]


def test_immortalize_makes_an_object_immortal() -> None:
    is_immortal = getattr(sys, "_is_immortal", None)
    if is_immortal is None or _boot.probe(_boot.IMMORTALIZER).address is None:
        pytest.skip("this interpreter can't say, or can't do it")
    thing = ["kept for good"]
    assert not is_immortal(thing)
    _boot.immortalize(thing)
    assert is_immortal(thing)
