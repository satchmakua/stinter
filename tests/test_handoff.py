"""Recording what a program hands to its threads, and naming it from the source."""

import concurrent.futures
import concurrent.futures.thread
import sys
import threading
from pathlib import Path

import pytest

from stinter import handoff
from stinter.handoff import SUBMIT, THREAD, HandOff, Recorder


def test_entries_go_one_level_into_small_containers() -> None:
    query = [0.25, 0.5, 0.75]
    big = list(range(handoff.ITEMS + 1))
    named = {"scale": 2.5, 7: "seven", (1, 2): "left out"}
    found = handoff.entries([(0, query), (1, big), ("options", named)])
    assert found[0] == (id(query), id(list), (0,))
    assert found[1:4] == [(id(item), id(float), (0, index)) for index, item in enumerate(query)]
    # A big list is recorded as itself only.
    assert found[4] == (id(big), id(list), (1,))
    # A dict's values, by key; only keys that are strings or integers.
    assert found[5:] == [
        (id(named), id(dict), ("options",)),
        (id(named["scale"]), id(float), ("options", "'scale'")),
        (id(named[7]), id(str), ("options", "7")),
    ]


SOURCE = """\
import threading
from concurrent.futures import ThreadPoolExecutor
worker = threading.Thread(target=scan, args=(points, query_point, 0, end))
other = threading.Thread(None, scan, "name", (points, query_point))
spread = threading.Thread(target=scan, args=(*pair, query_point))
keyed = threading.Thread(target=scan, kwargs={"points": points, "limit": 3})
pool.submit(scan, points, query_point, limit=3)
pool.map(scan, chunks)
"""


def at(line: int, kind: str = THREAD) -> HandOff:
    text = SOURCE.splitlines()[line - 1]
    start = text.index("threading") if kind == THREAD else text.index("pool")
    return HandOff(kind, "nearest.py", line, line, start, len(text), ())


@pytest.mark.parametrize(
    ("line", "kind", "where", "name"),
    [
        (3, THREAD, (1,), "query_point"),
        (3, THREAD, (1, 2), "query_point[2]"),
        (3, THREAD, (3,), "end"),
        (3, THREAD, (9,), None),
        # args given by position, as Thread's fourth argument.
        (4, THREAD, (0,), "points"),
        # A starred tuple doesn't say which argument is which.
        (5, THREAD, (1,), None),
        (6, THREAD, ("points",), "points"),
        (6, THREAD, ("missing",), None),
        (7, SUBMIT, (1,), "query_point"),
        (7, SUBMIT, ("limit",), "3"),
        # map hands over items of its iterables, not what is written.
        (8, SUBMIT, (0,), None),
    ],
)
def test_argument_text_names_what_was_handed_over(
    line: int, kind: str, where: handoff.Where, name: str | None
) -> None:
    assert handoff.argument_text(SOURCE, at(line, kind), where) == name


def test_argument_text_of_source_that_does_not_parse_is_none() -> None:
    assert handoff.argument_text("def broken(:\n", at(3), (0,)) is None


def test_call_text_puts_a_call_on_one_line(tmp_path: Path) -> None:
    source = tmp_path / "spread.py"
    source.write_text(
        "t = threading.Thread(\n    target=scan,\n    args=(points,),\n)\n" + "x" * 200 + "\n"
    )
    call = HandOff(THREAD, str(source), 1, 4, 4, 1, ())
    assert handoff.call_text(str(source), call) == (
        "threading.Thread( target=scan, args=(points,), )"
    )
    long = HandOff(THREAD, str(source), 5, 5, 0, 200, ())
    assert handoff.call_text(str(source), long) == "x" * (handoff.TEXT_LIMIT - 3) + "..."
    assert handoff.call_text(str(source), HandOff(THREAD, str(source), 1, None, 4, 1, ())) is None
    assert handoff.call_text(str(tmp_path / "gone.py"), call) is None


def take(*_: object) -> None:
    pass


def make_threads(points: list[list[float]], query_point: list[float]) -> None:
    worker = threading.Thread(target=take, args=(points, query_point))
    worker.start()
    worker.join()
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        pool.submit(max, query_point, key=abs).result()
        list(pool.map(len, [points]))


def test_the_recorder_notes_the_program_s_line_and_takes_itself_off() -> None:
    points = [[0.0, 1.0, 2.0]]
    query_point = [3.0, 4.0, 5.0]
    original_init = threading.Thread.__init__
    original_submit = concurrent.futures.thread.ThreadPoolExecutor.submit
    recorder = Recorder()
    recorder.start()
    try:
        make_threads(points, query_point)
    finally:
        recorded = recorder.stop()
    assert threading.Thread.__init__ is original_init
    assert concurrent.futures.thread.ThreadPoolExecutor.submit is original_submit
    here = Path(__file__).resolve()
    lines = Path(here).read_text().splitlines()
    mine = [each for each in recorded if Path(each.file).resolve() == here]
    # The pool's own worker threads are not the program's hand-offs; ``map`` is, through
    # the ``submit`` it calls, at the program's line.
    assert [(each.kind, lines[each.line - 1].strip()) for each in mine] == [
        (THREAD, "worker = threading.Thread(target=take, args=(points, query_point))"),
        (SUBMIT, "pool.submit(max, query_point, key=abs).result()"),
        (SUBMIT, "list(pool.map(len, [points]))"),
    ]
    first = next(each for each in mine if each.kind == THREAD)
    assert (id(query_point), id(list), (1,)) in first.objects
    assert (id(query_point[2]), id(float), (1, 2)) in first.objects

    (named,) = handoff.handed(query_point, [first])
    assert (named.line, named.argument) == (first.line, "query_point")
    assert named.text == "threading.Thread(target=take, args=(points, query_point))"
    (item,) = handoff.handed(query_point[2], [first, first])
    assert item.argument == "query_point[2]"
    # The same id with another type is another object.
    assert handoff.handed(object(), recorded) == ()
    assert id(query_point) in handoff.handed_ids(recorded)
    assert id(query_point[0]) not in handoff.handed_ids(recorded)


def test_caller_skips_the_standard_library() -> None:
    frame = handoff.caller(sys._getframe())
    assert frame is not None
    assert frame.f_code.co_name == "test_caller_skips_the_standard_library"
    assert handoff.caller(None) is None
