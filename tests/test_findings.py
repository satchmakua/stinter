"""Which named objects are findings, and in what order."""

from dataclasses import replace

import pytest

from stinter import findings
from stinter.resolve import Resolved, Unnamed

SHARED = Resolved(
    address=0x1000,
    type_name="functools.partial",
    look="functools.partial(<function f>, 1)",
    holders=(),
    fields=(),
    lines=(),
    samples=5000,
    threads=16,
    windows=100,
    overlap_windows=99,
    cycles=2_000_000,
    median_cycles=412,
)


@pytest.mark.parametrize(
    ("found", "expected"),
    [
        (SHARED, True),
        (replace(SHARED, samples=200, threads=2, windows=5, overlap_windows=1), True),
        # Too few samples to trust.
        (replace(SHARED, samples=199), False),
        # One thread: its own object, however busy (the per-thread control).
        (replace(SHARED, threads=1, overlap_windows=0), False),
        # Many threads, but never two at once: shared, not fought over.
        (replace(SHARED, overlap_windows=19), False),
        (replace(SHARED, windows=0, overlap_windows=0), False),
    ],
)
def test_is_finding(found: Resolved, expected: bool) -> None:
    assert findings.is_finding(found) is expected


def test_thresholds_can_be_changed() -> None:
    strict = findings.Thresholds(min_samples=10_000)
    assert not findings.is_finding(SHARED, strict)
    assert findings.is_finding(SHARED, findings.Thresholds(min_overlap=0.99))


def test_judge_orders_findings_by_time_not_by_count() -> None:
    often_but_cheap = replace(SHARED, address=1, samples=90_000, cycles=1_000)
    rare_but_costly = replace(SHARED, address=2, samples=300, cycles=9_000_000)
    alone = replace(SHARED, address=3, threads=1)
    brief = Unnamed(type_name="dict", lines=(), samples=400, threads=4)
    noise = Unnamed(type_name="dict", lines=(), samples=3, threads=2)
    lonely = Unnamed(type_name="dict", lines=(), samples=4000, threads=1)

    verdict = findings.judge([often_but_cheap, alone, rare_but_costly], [noise, brief, lonely])
    assert verdict.findings == (rare_but_costly, often_but_cheap)
    assert verdict.uncontended == (alone,)
    assert verdict.short_lived == (brief,)
    assert verdict.thresholds == findings.DEFAULT

    assert findings.judge([], []).findings == ()
