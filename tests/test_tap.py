"""The tap on the real interpreter: patch it, run the reproducer, read what was seen.

Each test runs a fresh interpreter, because a process starts the tap at most once.
"""

import json
import os
import platform
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from stinter.interpreter import current, refusal

BENCH = Path(__file__).parent.parent / "bench"

pytestmark = pytest.mark.skipif(
    refusal(current()) is not None,
    reason="needs free-threaded CPython 3.14 or 3.15 on Linux, x86-64 or aarch64, GIL off",
)

# Runs one R1 mode under the tap and prints what the tap saw, with the addresses of the
# objects the reproducer is known to contend on.
UNDER_TAP = """
import json, sys
sys.path.insert(0, sys.argv[1])
import _harness, r1_partial
from stinter import _boot

worker = {"shared": r1_partial.call_shared, "perthread": r1_partial.call_own}[sys.argv[2]]
_boot.start()
_harness.measure(worker, int(sys.argv[3]), 0.5)
stopped = _boot.stop()
partial = r1_partial.SHARED
print(json.dumps({
    "stopped": stopped,
    "known": {"func": id(partial.func), "args": id(partial.args), "keywords": id(partial.keywords)},
    "worker_code": id(worker.__code__),
    "snapshot": _boot.snapshot(),
}))
"""


def python(*arguments: str) -> subprocess.CompletedProcess[str]:
    """Run this interpreter with the given arguments and capture what it prints."""
    return subprocess.run([sys.executable, *arguments], capture_output=True, text=True, check=False)


def under_tap(mode: str, threads: int) -> dict[str, Any]:
    result = python("-c", UNDER_TAP, str(BENCH), mode, str(threads))
    assert result.returncode == 0, result.stderr
    seen: dict[str, Any] = json.loads(result.stdout)
    return seen


# Runs R2's shared mode under the tap: every thread resolves one singleton through one
# container, on both supported versions.
R2_UNDER_TAP = """
import json, sys
sys.path.insert(0, sys.argv[1])
import _harness, r2_modern_di
from modern_di import Scope
from stinter import _boot

_boot.start()
_harness.measure(r2_modern_di.resolve_shared, int(sys.argv[2]), 0.5)
_boot.stop()
print(json.dumps({"scope": id(Scope.APP), "snapshot": _boot.snapshot(8)}))
"""


@pytest.mark.skipif(
    sys.version_info < (3, 15),
    reason="the tap sees R1 on 3.15; on 3.14's x86-64 build R1's drops are inline, unseen",
)
def test_the_tap_names_the_addresses_r1_contends_on() -> None:
    seen = under_tap("shared", 8)
    snapshot = seen["snapshot"]
    assert seen["stopped"] is True
    assert snapshot["rate"] == 64
    assert snapshot["running"] is False
    assert snapshot["dropped"] == 0
    assert snapshot["untracked"] == 0

    # The three most sampled addresses are the partial's function, arguments and
    # keywords: the objects CPython issue 159157 says every call takes and drops.
    top = snapshot["objects"][:3]
    assert {row["address"] for row in top} == set(seen["known"].values())
    for row in top:
        assert row["samples"] >= 200
        assert row["threads"] == 8
        assert row["overlap_windows"] >= 0.5 * row["windows"]
        # The calls were timed. The sum says so on any counter; the median only where a
        # tick is shorter than a call, which aarch64 doesn't promise.
        assert row["cycles"] > 0
        if platform.machine() == "x86_64":
            assert row["median_cycles"] > 0
        # Every sample was taken in the worker's loop, and names its C caller.
        assert {site[0] for site in row["sites"]} == {seen["worker_code"]}
        assert all(site[2] != 0 for site in row["sites"])
    # Nothing else comes close.
    assert all(row["samples"] < 50 for row in snapshot["objects"][3:])


def test_the_tap_sees_what_r2_shares_on_both_versions() -> None:
    result = python("-c", R2_UNDER_TAP, str(BENCH), "8")
    assert result.returncode == 0, result.stderr
    seen = json.loads(result.stdout)
    snapshot = seen["snapshot"]
    assert snapshot["dropped"] == 0

    # Every resolve passes the container's scope, one enum member, through the shared
    # path on all eight threads.
    rows = {row["address"]: row for row in snapshot["objects"]}
    scope = rows[seen["scope"]]
    assert scope["samples"] >= 1000
    assert scope["threads"] == 8
    assert scope["overlap_windows"] >= 0.5 * scope["windows"]

    # The tap timed its uncontended decrements before it patched anything, and kept the
    # clocks the cost figures need. On x86-64 both figures are medians, so each is at least
    # one step of the counter. Which is larger isn't checked: they are timed in separate
    # loops, and either can land a step above the other. On aarch64 both are means, and the
    # timing alone can be too small a fraction of a tick to count on.
    assert snapshot["calibration_calls"] == 100_000
    assert snapshot["uncontended_cycles"] > 0
    if platform.machine() == "x86_64":
        assert snapshot["timer_cycles"] > 0
    assert snapshot["cpu_seconds"] > 0
    assert snapshot["ticks_per_second"] > 1e6


def test_the_per_thread_control_shares_nothing_worth_sampling() -> None:
    snapshot = under_tap("perthread", 8)["snapshot"]
    assert snapshot["dropped"] == 0
    assert all(row["samples"] < 50 for row in snapshot["objects"])


def test_a_program_prints_the_same_thing_under_the_tap() -> None:
    program = (
        "import os, runpy, sys; from stinter import _boot; _boot.start(); "
        "sys.argv = sys.argv[1:]; sys.path.insert(0, os.path.dirname(sys.argv[0])); "
        "runpy.run_path(sys.argv[0], run_name='__main__')"
    )
    result = python("-c", program, str(BENCH / "r1_partial.py"), "shared", "0.2", "4")
    assert result.returncode == 0, result.stderr
    assert re.fullmatch(
        r"calls/s=\d+\.\d\dM  r1_partial shared, 4 threads, 0\.2 s, CPython 3\.\d+\.\d+, GIL off",
        result.stdout.strip(),
    )
    assert result.stderr == ""


def test_the_tap_refuses_once_another_thread_is_running() -> None:
    program = """
import threading
from stinter import _boot
gate = threading.Event()
other = threading.Thread(target=gate.wait)
other.start()
try:
    _boot.start()
except _boot.TapRefused as refused:
    print(refused)
gate.set()
other.join()
print(_boot.snapshot()["rate"], _boot.stop())
"""
    result = python("-c", program)
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        "2 threads are already running, and the interpreter can only be patched while there is one.",
        "0 False",
    ]


def test_the_tap_starts_once() -> None:
    program = """
from stinter import _boot
_boot.start(8)
try:
    _boot.start(8)
except _boot.TapRefused as refused:
    print(refused)
print(_boot.snapshot()["running"], _boot.stop(), _boot.stop())
print(_boot.snapshot()["rate"])
try:
    _boot.examine()
except _boot.TapRefused as refused:
    print(refused)
"""
    result = python("-c", program)
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        "The tap has already been started once in this process.",
        "True True False",
        "8",
        "The tap has already been started once in this process.",
    ]


def test_a_tap_that_cannot_start_its_collector_takes_the_patch_out() -> None:
    # A thread stack larger than the address space: the system refuses the thread, after
    # the patch is written.
    program = """
from stinter import _boot
before = _boot.probe(_boot.HOOK_TARGET).entry
try:
    _boot.start()
except _boot.TapRefused as refused:
    print(refused)
print(_boot.probe(_boot.HOOK_TARGET).entry == before)
"""
    result = subprocess.run(
        [sys.executable, "-c", program],
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, "RUST_MIN_STACK": str(1 << 50)},
    )
    assert result.returncode == 0, result.stderr
    said, untouched = result.stdout.splitlines()
    assert said.startswith("Can't start the collector thread: ")
    assert "put back" not in said
    assert untouched == "True"


def test_a_forked_child_records_nothing() -> None:
    program = """
import os, sys
from stinter import _boot
_boot.start(1)
child = os.fork()
if child == 0:
    shared = [object() for _ in range(1000)]
    del shared
    os._exit(0)
_, status = os.waitpid(child, 0)
print(os.waitstatus_to_exitcode(status))
"""
    result = python("-c", program)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "0"
