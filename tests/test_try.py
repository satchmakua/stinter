"""`stinter try --immortal`: the pure parts as tables, then the real command on R1."""

import os
import re
import subprocess
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from stinter import try_
from stinter.interpreter import GIL_REFUSAL, current, refusal
from stinter.try_ import Hot, Target, TryError, Unreachable

RATE = r"calls/s=([\d.]+)M"
R1 = str(Path(__file__).parent.parent / "bench" / "r1_partial.py")
# With few cores a drop can cost about what an uncontended one does, and then the
# profiling run finds nothing that passes the cost thresholds.
FEW_CORES = (os.process_cpu_count() or 1) < 8

needs_supported_interpreter = pytest.mark.skipif(
    refusal(current()) is not None,
    reason="needs free-threaded CPython 3.14 or 3.15 on Linux, x86-64 or aarch64, GIL off",
)

# A program with a global, one thread, and a last line that says whether the global
# ended up immortal.
PROGRAM = (
    "import sys, threading\n"
    "X = [1]\n"
    "worker = threading.Thread(target=len, args=(X,))\n"
    "worker.start()\n"
    "worker.join()\n"
    "print(sys._is_immortal(X))\n"
)


def module(name: str, file: str | None = None, **names: object) -> ModuleType:
    made = ModuleType(name)
    if file is not None:
        made.__file__ = file
    vars(made).update(names)
    return made


@pytest.mark.parametrize(
    ("text", "target"),
    [
        ("app:SHARED", Target("app", "SHARED")),
        ("pkg.settings:CONFIG.cache.items", Target("pkg.settings", "CONFIG", ("cache", "items"))),
        ("__main__:x", Target("__main__", "x")),
        ("app:REGISTRY['main']", Target("app", "REGISTRY", ("['main']",))),
        ("app:Q[0].real", Target("app", "Q", ("[0]", "real"))),
    ],
)
def test_parse_target(text: str, target: Target) -> None:
    assert try_.parse_target(text) == target
    assert str(target) == text


@pytest.mark.parametrize(
    "text",
    ["SHARED", "app:", ":SHARED", "app:SHARED.", "my-app:X", "a:b:c", "app:Q[x]", "app:f()"],
)
def test_parse_target_refuses_other_shapes(text: str) -> None:
    with pytest.raises(TryError, match="--immortal takes MODULE:NAME"):
        try_.parse_target(text)


def test_target_label_is_what_the_program_writes() -> None:
    assert Target("app", "SHARED").label == "SHARED"
    assert Target("app", "APP", ("cache",)).label == "APP.cache"
    assert Target("app", "REGISTRY", ("['main']", "cache")).label == "REGISTRY['main'].cache"


def test_the_program_s_own_module_answers_to_its_file_name() -> None:
    script = module("__main__", "/work/bench/r1_partial.py")
    assert try_.program_names(script) == {"__main__", "r1_partial"}
    run_with_m = module("__main__", "/work/pkg/__main__.py")
    run_with_m.__spec__ = SimpleNamespace(name="pkg.__main__")  # type: ignore[assignment]
    assert try_.program_names(run_with_m) == {"__main__", "pkg", "pkg.__main__"}
    assert try_.program_names(module("__main__")) == {"__main__"}


def test_locate_follows_the_global_then_the_attributes() -> None:
    cache = {"k": 1}
    config = SimpleNamespace(cache=cache)
    modules = {
        "__main__": module("__main__", "/work/app.py", CONFIG=config),
        "settings": module("settings", LIMIT=[3]),
    }
    assert try_.locate(Target("app", "CONFIG"), modules) is config
    assert try_.locate(Target("__main__", "CONFIG", ("cache",)), modules) is cache
    assert try_.locate(Target("settings", "LIMIT"), modules) == [3]


class Doubled:
    """A descriptor: reading it through its class gives 2, not itself."""

    def __get__(self, instance: object, owner: type | None = None) -> int:
        return 2


class Holder:
    plain = [1]
    doubled = Doubled()
    counted = staticmethod(len)


class Child(Holder):
    pass


def test_locate_reads_a_class_attribute_as_the_report_names_it() -> None:
    modules = {"__main__": module("__main__", "/work/app.py", Holder=Holder, Child=Child)}
    assert try_.locate(Target("app", "Holder", ("plain",)), modules) is Holder.plain
    assert try_.locate(Target("app", "Holder", ("doubled",)), modules) is vars(Holder)["doubled"]
    assert isinstance(try_.locate(Target("app", "Child", ("counted",)), modules), staticmethod)
    assert try_.locate(Target("app", "Child", ("__name__",)), modules) == "Child"


@pytest.mark.parametrize(
    ("target", "says"),
    [
        (Target("other", "X"), "The program didn't load a module named other."),
        (Target("app", "MISSING"), "The module app has no global named MISSING."),
        (
            Target("app", "CONFIG", ("cache", "nope")),
            "app:CONFIG.cache has no attribute nope that can be read.",
        ),
    ],
)
def test_locate_says_what_it_could_not_find(target: Target, says: str) -> None:
    config = SimpleNamespace(cache={})
    modules = {"__main__": module("__main__", "/work/app.py", CONFIG=config)}
    with pytest.raises(Unreachable) as raised:
        try_.locate(target, modules)
    assert str(raised.value) == says


def test_choose_takes_the_target_and_the_attributes_worth_taking() -> None:
    shared_tuple = (1,)
    name = "a string"
    thing = SimpleNamespace(args=shared_tuple, again=shared_tuple, name=name, forever=None)
    modules = {"__main__": module("__main__", "/work/app.py", SHARED=thing)}
    chosen = try_.choose(
        Target("app", "SHARED"),
        ["args", "again", "name", "forever", "missing"],
        modules,
        is_immortal=lambda each: each is None,
    )
    # Not twice, not a string, not what is immortal already, not what isn't there.
    assert chosen == [("SHARED", thing), ("SHARED.args", shared_tuple)]


def test_choose_takes_items_of_a_list_or_dict() -> None:
    # Made at run time: a literal would be an immortal constant, and left out.
    query_point = [float(quarter) / 4 for quarter in (1, 2)]
    settings = {"scale": float("2.5")}
    modules = {"__main__": module("__main__", "/work/app.py", Q=query_point, S=settings)}
    chosen = try_.choose(Target("app", "Q"), ["[0]", "[1]", "[5]", "[x"], modules)
    assert chosen == [("Q", query_point), ("Q[0]", 0.25), ("Q[1]", 0.5)]
    assert chosen[1][1] is query_point[0]
    chosen = try_.choose(Target("app", "S"), ["['scale']"], modules)
    assert chosen == [("S", settings), ("S['scale']", 2.5)]
    assert try_.field_label("[0]") == "[0]"
    assert try_.field_label("args") == ".args"
    with pytest.raises(LookupError):
        try_.item(SimpleNamespace(), "[0]")


def test_choose_refuses_a_string_and_what_is_immortal_already() -> None:
    modules = {"__main__": module("__main__", "/work/app.py", KEY="key", NOTHING=None)}
    with pytest.raises(Unreachable, match=r"app:KEY is a str\. Strings become immortal through"):
        try_.choose(Target("app", "KEY"), [], modules)
    with pytest.raises(Unreachable, match="app:NOTHING is immortal already"):
        try_.choose(Target("app", "NOTHING"), [], modules, is_immortal=lambda each: each is None)


@pytest.mark.parametrize(
    ("hot", "unprofiled", "line"),
    [
        (
            Hot(finding=True, fields=("args", "func", "keywords")),
            None,
            "Immortal: SHARED and its .args, .func and .keywords, hot with it when profiled "
            "at 16 threads.",
        ),
        (
            Hot(finding=True, fields=("cache",), unreachable=2),
            None,
            "Immortal: SHARED and its .cache, hot with it when profiled at 16 threads. "
            "2 more hot objects under it can't be reached by attribute and stay as they are.",
        ),
        (Hot(finding=True), None, "Immortal: SHARED, a finding when profiled at 16 threads."),
        (
            Hot(finding=False),
            None,
            "Immortal: SHARED. It was not a finding when profiled at 16 threads, so little "
            "should change.",
        ),
        (None, None, "Immortal: SHARED alone (--only)."),
        (
            None,
            "The tap can't patch this processor's machine code; x86-64 and aarch64 only.",
            "Immortal: SHARED alone. Not profiled to see what is hot with it: The tap can't "
            "patch this processor's machine code; x86-64 and aarch64 only.",
        ),
    ],
)
def test_immortal_line(hot: Hot | None, unprofiled: str | None, line: str) -> None:
    assert try_.immortal_line(Target("app", "SHARED"), 16, hot, unprofiled) == line


def test_gain_reads_rates_and_times_the_right_way_round() -> None:
    assert try_.gain(3.0, 180.0, higher_is_better=True) == 60.0
    assert try_.gain(8.0, 2.0, higher_is_better=False) == 4.0


def test_the_table_lines_up() -> None:
    assert try_.header("SHARED") == "threads        before  SHARED immortal      gain"
    assert try_.row(16, 3.09, 174.97, "SHARED", higher_is_better=True) == (
        "     16          3.09           174.97    56.62x"
    )
    assert try_.header("X") == "threads        before    X immortal      gain"
    assert try_.row(1, 2.0, 1.0, "X", higher_is_better=False) == (
        "      1          2.00          1.00     2.00x"
    )


def stinter_try(
    *arguments: str, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "stinter", "try", *arguments],
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, **(env or {})},
    )


def loader(*arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "stinter.try_", *arguments],
        capture_output=True,
        text=True,
        check=False,
    )


@needs_supported_interpreter
def test_r1_prints_both_curves_and_the_gain() -> None:
    result = stinter_try(
        "--immortal", "r1_partial:SHARED", "--threads", "1,4", "--repeat", "1", "--rate", RATE,
        "--", sys.executable, R1, "shared", "0.3", "{threads}",
    )  # fmt: skip
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stderr == ""
    lines = result.stdout.splitlines()
    assert lines[0].startswith("Immortal: SHARED")
    assert lines[1] == ""
    assert lines[2] == try_.header("SHARED")
    one = re.fullmatch(r" +1 +[\d.,]+ +[\d.,]+ +(\d+\.\d\d)x", lines[3])
    four = re.fullmatch(r" +4 +[\d.,]+ +[\d.,]+ +(\d+\.\d\d)x", lines[4])
    assert one and four
    assert lines[5] == "Rates as the program printed them; gain is immortal over before."
    assert lines[6].startswith("Each row is the median of 1 run, after one warm-up run.")
    assert lines[7] == try_.EXPERIMENT_ONLY
    assert len(lines) == 8
    unfought = lines[0].startswith("Immortal: SHARED. It was not a finding")
    if sys.version_info >= (3, 15) and not (unfought and FEW_CORES):
        # CPython issue 159157: on 3.15 the partial's fields are what the threads fight
        # over. How much faster the program gets without that is the machine's to say:
        # 20 times on 16 cores, 1.3 times on a 4-core CI runner, where a drop may not
        # cost enough for the partial to be a finding at all.
        assert lines[0] == (
            "Immortal: SHARED and its .args, .func and .keywords, hot with it when "
            "profiled at 4 threads."
        )
    elif sys.version_info >= (3, 15):
        assert unfought
    else:
        # On 3.14 each call takes and drops a reference to the partial itself. Whether the
        # tap sees that drop is the build's doing: uv's x86-64 build of 3.14.10 has it
        # inline in the interpreter's call handler, so nothing is shared there, and its
        # aarch64 build calls `_Py_DecRefShared` for it (DESIGN.md §9).
        assert unfought or lines[0] == "Immortal: SHARED, a finding when profiled at 4 threads."


@needs_supported_interpreter
def test_only_skips_the_profiling_run() -> None:
    result = stinter_try(
        "--immortal", "r1_partial:SHARED", "--only", "--threads", "2", "--repeat", "1",
        "--rate", RATE, "--", sys.executable, R1, "shared", "0.1", "{threads}",
    )  # fmt: skip
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.splitlines()[0] == "Immortal: SHARED alone (--only)."


@needs_supported_interpreter
def test_without_a_rate_it_measures_wall_time_and_says_so() -> None:
    result = stinter_try(
        "--immortal", "__main__:X", "--only", "--threads", "1", "--repeat", "1",
        "--", sys.executable, "-c", PROGRAM, "{threads}",
    )  # fmt: skip
    assert result.returncode == 0, result.stdout + result.stderr
    assert (
        "Seconds of wall time; gain is before over immortal. A program that runs for a set "
        "time and prints its rate needs --rate."
    ) in result.stdout


@needs_supported_interpreter
def test_a_name_the_program_does_not_have_stops_it_before_any_curve() -> None:
    result = stinter_try(
        "--immortal", "r1_partial:NOPE", "--threads", "2", "--repeat", "1", "--rate", RATE,
        "--", sys.executable, R1, "shared", "0.1", "{threads}",
    )  # fmt: skip
    assert result.returncode == 1
    assert result.stdout == ""
    assert result.stderr.strip() == (
        f"The module r1_partial has no global named NOPE. {try_.OTHER_WAY}"
    )


@needs_supported_interpreter
def test_with_only_the_same_mistake_stops_it_at_the_first_run() -> None:
    result = stinter_try(
        "--immortal", "r1_partial:NOPE", "--only", "--threads", "2", "--repeat", "1",
        "--rate", RATE, "--", sys.executable, R1, "shared", "0.1", "{threads}",
    )  # fmt: skip
    assert result.returncode == 1
    assert result.stderr.strip() == (
        "The command exited with status 1 at 2 threads: Nothing was made immortal. "
        "The module r1_partial has no global named NOPE."
    )
    assert result.stdout.splitlines() == [
        "Immortal: NOPE alone (--only).",
        "",
        try_.header("NOPE"),
    ]


@pytest.mark.parametrize(
    ("arguments", "status", "says"),
    [
        (["--immortal", "SHARED", "--", sys.executable, R1, "{threads}"], 1, "--immortal takes"),
        (["--immortal", "a:B", "--", sys.executable, R1], 1, "no {threads} in it"),
        (["--immortal", "a:B", "--", "ls", "{threads}"], 2, "ls starts something else"),
        (
            ["--immortal", "a:B", "--threads", "0", "--", sys.executable, R1, "{threads}"],
            1,
            "--threads takes whole numbers above zero",
        ),
    ],
)
@needs_supported_interpreter
def test_what_cannot_be_measured_is_refused(arguments: list[str], status: int, says: str) -> None:
    result = stinter_try(*arguments)
    assert result.returncode == status
    assert says in result.stderr
    assert result.stdout == ""


@needs_supported_interpreter
def test_with_the_gil_on_it_refuses_in_the_design_s_words() -> None:
    result = stinter_try(
        "--immortal", "a:B", "--", sys.executable, R1, "{threads}", env={"PYTHON_GIL": "1"}
    )
    assert result.returncode == 1
    assert result.stderr.strip() == GIL_REFUSAL
    assert result.stdout == ""


@needs_supported_interpreter
def test_the_loader_makes_the_object_immortal_before_the_first_thread() -> None:
    plain = loader("--", sys.executable, "-c", PROGRAM)
    assert (plain.returncode, plain.stdout, plain.stderr) == (0, "False\n", "")
    immortal = loader("--immortal", "__main__:X", "--", sys.executable, "-c", PROGRAM)
    assert (immortal.returncode, immortal.stdout, immortal.stderr) == (0, "True\n", "")


@needs_supported_interpreter
def test_the_loader_makes_the_named_attributes_immortal_too() -> None:
    program = (
        "import functools, sys, threading\n"
        "P = functools.partial(len, 'x')\n"
        "worker = threading.Thread(target=P)\n"
        "worker.start()\n"
        "worker.join()\n"
        "print(sys._is_immortal(P), sys._is_immortal(P.args), sys._is_immortal(P.keywords))\n"
    )
    result = loader(
        "--immortal", "__main__:P", "--also", "args,nope", "--", sys.executable, "-c", program
    )
    assert (result.returncode, result.stdout, result.stderr) == (0, "True True False\n", "")


@pytest.mark.parametrize(
    ("target", "program", "says"),
    [
        ("__main__:Y", PROGRAM, "The module __main__ has no global named Y."),
        ("__main__:X", "X = [1]\n", "The program never started a thread."),
        ("__main__:X.nope", PROGRAM, "__main__:X has no attribute nope that can be read."),
    ],
)
@needs_supported_interpreter
def test_the_loader_says_when_nothing_was_made_immortal(
    target: str, program: str, says: str
) -> None:
    result = loader("--immortal", target, "--", sys.executable, "-c", program)
    assert result.returncode == 1
    assert result.stderr.strip() == f"Nothing was made immortal. {says}"


@needs_supported_interpreter
def test_the_loader_passes_the_program_s_own_failure_through() -> None:
    result = loader("--immortal", "__main__:X", "--", sys.executable, "-c", "raise SystemExit(7)")
    assert result.returncode == 7
    assert result.stderr == ""
    refused = loader("--", "ls")
    assert refused.returncode == 2
    assert "ls starts something else" in refused.stderr
