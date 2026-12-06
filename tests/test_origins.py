"""Where findings were created: definition lines, and the second run of ``--origins``."""

import subprocess
import sys
import tracemalloc
from types import ModuleType, SimpleNamespace

import pytest

from stinter import origins, resolve
from stinter.origins import Wanted
from stinter.resolve import DEFINED, Created, Holder, Resolved


def found(address: int, *holders: Holder, type_name: str = "dict") -> Resolved:
    return Resolved(
        address=address,
        type_name=type_name,
        look=None,
        holders=holders,
        fields=(),
        lines=(),
        samples=1,
        threads=1,
        windows=1,
        overlap_windows=0,
        cycles=1,
        median_cycles=1,
    )


def test_wanted_lists_what_a_name_holds() -> None:
    held = Holder("__main__", "REGISTRY['main']", "/w/app.py", 4, kind="item")
    odd = Holder("__main__", "not a path!", None, None)
    wants = origins.wanted([found(0x10, held), found(0x20), found(0x30, odd)])
    assert wants == [Wanted(key="0x10", type_name="dict", target="__main__:REGISTRY['main']")]


def build() -> dict[str, int]:
    return {"made": 1}


def test_allocated_finds_the_object_again_and_its_line(monkeypatch: pytest.MonkeyPatch) -> None:
    # Tracing started halfway through a process can't place an object whose memory came
    # from a free list filled before; the real run traces from the start. Here the
    # answer tracemalloc gives is stood in for.
    made = build()
    frame = SimpleNamespace(filename="/w/app.py", lineno=7)
    monkeypatch.setattr(
        tracemalloc, "get_object_traceback", lambda thing: [frame] if thing is made else None
    )
    module = ModuleType("app")
    module.REGISTRY = {"main": made, "other": {}}  # type: ignore[attr-defined]
    wants = [
        Wanted("0x10", "dict", "app:REGISTRY['main']"),
        Wanted("0x20", "list", "app:REGISTRY['main']"),
        Wanted("0x30", "dict", "app:MISSING"),
        Wanted("0x40", "dict", "app:REGISTRY['other']"),
    ]
    # Not the other type, not what isn't there, not what tracemalloc can't place.
    assert origins.allocated(wants, {"app": module}) == {"0x10": ["/w/app.py", 7]}


def test_defined_at_gives_a_function_or_class_its_own_line() -> None:
    assert resolve.defined_at(build) == Created(__file__, build.__code__.co_firstlineno, DEFINED)
    assert resolve.defined_at(build.__code__) == resolve.defined_at(build)
    created = resolve.defined_at(Wanted)
    assert created is not None
    assert created.file == origins.__file__
    assert created.how == DEFINED
    assert resolve.defined_at({"made": 1}) is None
    assert resolve.defined_at(sys) is None


@pytest.mark.parametrize(
    ("status", "stderr", "said"),
    [
        (
            -9,
            "",
            "stopped by SIGKILL, most likely out of memory: tracemalloc keeps a record of "
            "every live allocation",
        ),
        (-15, "", "stopped by SIGTERM"),
        (-99, "", "stopped by signal 99"),
        (1, "Traceback (most recent call last):\nValueError: bad\n", "ValueError: bad"),
        (3, "", "status 3"),
    ],
)
def test_ended_says_how_a_second_run_stopped(status: int, stderr: str, said: str) -> None:
    result = subprocess.CompletedProcess[str](["python"], status, "", stderr)
    assert origins.ended(result) == said
