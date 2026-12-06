"""Which named objects are findings, and in what order."""

from dataclasses import replace

import pytest

from stinter import findings
from stinter.resolve import TRACED, Created, Resolved, Unnamed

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
# 5,000 samples of 400 ticks, 16 of them the timer's, at 1 in 64: 122.88 million ticks,
# a quarter of the CPU time.
BASELINE = findings.Baseline(uncontended=21, timer=16, cpu_ticks=491_520_000, rate=64)


@pytest.mark.parametrize(
    ("found", "expected"),
    [
        (SHARED, True),
        (
            replace(SHARED, samples=200, threads=2, windows=5, overlap_windows=1, cycles=80_000),
            True,
        ),
        # Too few samples to trust.
        (replace(SHARED, samples=199), False),
        # One thread: its own object, however busy (the per-thread control).
        (replace(SHARED, threads=1, overlap_windows=0), False),
        # Many threads, but never two at once: shared, not fought over.
        (replace(SHARED, overlap_windows=19), False),
        (replace(SHARED, windows=0, overlap_windows=0), False),
        # Every thread at once, but a drop costs about what it costs alone: shared,
        # not fought over. 31.4 ticks on average is under 1.5 times the uncontended 21;
        # 31.5 is not. The median doesn't enter into it.
        (replace(SHARED, cycles=157_000), False),
        (replace(SHARED, cycles=157_500), True),
        (replace(SHARED, cycles=157_500, median_cycles=21), True),
        # Fought over, but it adds up to under 1% of the CPU time.
        (replace(SHARED, samples=1000, cycles=92_000), False),
        (replace(SHARED, samples=1000, cycles=93_000), True),
    ],
)
def test_is_finding(found: Resolved, expected: bool) -> None:
    assert findings.is_finding(found, BASELINE) is expected


def test_thresholds_can_be_changed() -> None:
    strict = findings.Thresholds(min_samples=10_000)
    assert not findings.is_finding(SHARED, BASELINE, strict)
    assert findings.is_finding(SHARED, BASELINE, findings.Thresholds(min_overlap=0.99))
    assert not findings.is_finding(SHARED, BASELINE, findings.Thresholds(min_cost_ratio=20.0))
    assert not findings.is_finding(SHARED, BASELINE, findings.Thresholds(min_share=0.26))
    assert findings.is_finding(SHARED, BASELINE, findings.Thresholds(min_share=0.25))


def test_the_cost_is_a_lower_bound_in_the_runs_own_units() -> None:
    # The cost ratio reads the mean drop, 2,000,000 ticks over 5,000 samples.
    assert findings.mean_ticks(SHARED) == 400
    assert findings.cost_ratio(SHARED, BASELINE) == pytest.approx(400 / 21)
    # The timer's 16 ticks come off each of the 5,000 samples before scaling by the rate.
    assert findings.estimated_ticks(SHARED, BASELINE) == (2_000_000 - 5000 * 16) * 64
    assert findings.share(SHARED, BASELINE) == pytest.approx(0.25)
    # Samples cheaper than the timer itself never count as negative time.
    assert findings.estimated_ticks(replace(SHARED, cycles=10), BASELINE) == 0
    # With nothing to measure against, nothing is claimed.
    blank = findings.Baseline(uncontended=0, timer=0, cpu_ticks=0.0, rate=0)
    assert (findings.cost_ratio(SHARED, blank), findings.share(SHARED, blank)) == (0.0, 0.0)
    assert not findings.is_finding(SHARED, blank)


def test_the_baseline_comes_from_the_taps_snapshot() -> None:
    snapshot = {
        "rate": 64,
        "uncontended_cycles": 24,
        "timer_cycles": 18,
        "cpu_seconds": 2.0,
        "ticks_per_second": 2.5e9,
    }
    assert findings.baseline(snapshot) == findings.Baseline(  # type: ignore[arg-type]
        uncontended=24, timer=18, cpu_ticks=5e9, rate=64, ticks_per_second=2.5e9
    )


def test_judge_orders_findings_by_time_not_by_count() -> None:
    often_but_cheap = replace(SHARED, address=1, samples=90_000, cycles=9_000_000)
    rare_but_costly = replace(SHARED, address=2, samples=300, cycles=9_000_000)
    # Shared, but the threads were never on it in the same window.
    calm = replace(SHARED, address=3, overlap_windows=0)
    alone = replace(SHARED, address=4, threads=1)
    brief = Unnamed(
        address=0x2000,
        type_name="dict",
        lines=(),
        samples=400,
        threads=4,
        windows=10,
        overlap_windows=9,
        cycles=160_000,
        median_cycles=400,
    )
    noise = Unnamed(
        address=0x3000,
        type_name="dict",
        lines=(),
        samples=3,
        threads=2,
        windows=10,
        overlap_windows=9,
        cycles=160_000,
        median_cycles=400,
    )
    lonely = Unnamed(
        address=0x4000,
        type_name="dict",
        lines=(),
        samples=4000,
        threads=1,
        windows=10,
        overlap_windows=9,
        cycles=160_000,
        median_cycles=400,
    )

    # Named because they were alive at the end, but one thread's alone, or sampled a
    # handful of times: neither was shared in any sense worth counting.
    passing = replace(SHARED, address=9, samples=3)
    verdict = findings.judge(
        [often_but_cheap, calm, alone, rare_but_costly, passing],
        [noise, brief, lonely],
        BASELINE,
    )
    # The same sampled ticks, but 90,000 samples' worth of them were the timer's.
    assert verdict.findings == (rare_but_costly, often_but_cheap)
    assert verdict.uncontended == (calm,)
    assert verdict.short_lived == (brief,)
    assert (verdict.thresholds, verdict.baseline) == (findings.DEFAULT, BASELINE)

    assert findings.judge([], [], BASELINE).findings == ()


def test_a_creation_line_changes_no_number_and_no_verdict() -> None:
    # ``--origins`` judges the first run's objects again with only `created` filled in.
    plain = [SHARED, replace(SHARED, address=2, samples=1000, cycles=92_000)]
    placed = [replace(each, created=Created("/w/app.py", 7, TRACED)) for each in plain]
    before = findings.judge(plain, [], BASELINE)
    after = findings.judge(placed, [], BASELINE)
    assert tuple(replace(each, created=None) for each in after.findings) == before.findings
    assert len(before.findings) == 1
    assert tuple(replace(each, created=None) for each in after.uncontended) == before.uncontended
