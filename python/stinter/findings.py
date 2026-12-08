"""Decide which named objects are findings, and in what order (DESIGN.md §4.3).

Sharing is not contention: an object many threads reach is only a finding when the
threads were on it at the same time, often enough to trust, when dropping a reference
to it cost several times what it costs with nobody else there, and when that added up
to a share of the program's CPU time worth a person's attention.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

from stinter.resolve import HOT_SAMPLES, HOT_THREADS, Resolved, Unnamed

if TYPE_CHECKING:
    from stinter._tap import Snapshot

MIN_SAMPLES = HOT_SAMPLES
"""Sampled calls an object needs: enough to trust its numbers."""

MIN_THREADS = HOT_THREADS
"""Distinct threads that must have been sampled on it."""

MIN_OVERLAP = 0.20
"""The share of its windows in which two or more threads must have been sampled on it."""

MIN_COST_RATIO = 1.5
"""How many times the uncontended cost a drop on it must take, on average."""

MIN_SHARE = 0.01
"""The share of the threads' CPU time its drops must add up to, at least."""


@dataclass(frozen=True, slots=True)
class Thresholds:
    """What an object has to pass to be a finding.

    Attributes:
        min_samples: Sampled calls on it.
        min_threads: Distinct threads sampled on it.
        min_overlap: The share of its windows with two or more threads on it.
        min_cost_ratio: Its mean ticks per drop, over the calibrated uncontended drop.
        min_share: The share of the threads' CPU time its drops took, at least.
    """

    min_samples: int = MIN_SAMPLES
    min_threads: int = MIN_THREADS
    min_overlap: float = MIN_OVERLAP
    min_cost_ratio: float = MIN_COST_RATIO
    min_share: float = MIN_SHARE


DEFAULT = Thresholds()
"""The thresholds a run applies unless told otherwise."""


@dataclass(frozen=True, slots=True)
class Baseline:
    """What a run's costs are measured against (DESIGN.md §4.3).

    Attributes:
        uncontended: The ticks one drop typically takes with nobody else on the object,
            timed at start the way a sample is: the median on x86-64, and on aarch64,
            where the counter can be too coarse for one, the mean.
        timer: The ticks the timing itself adds to each sample, summed up the same way.
        cpu_ticks: The CPU time all the threads used over the run, in ticks.
        rate: The sampling rate: 1 call in this many.
        ticks_per_second: How many ticks one second took over the run, which turns any
            figure in ticks into time; 0 when it wasn't measured.
    """

    uncontended: float
    timer: float
    cpu_ticks: float
    rate: int
    ticks_per_second: float = 0.0


class Sampled(Protocol):
    """What the thresholds read of an object, named or not."""

    @property
    def samples(self) -> int:
        """Sampled calls on it."""

    @property
    def threads(self) -> int:
        """Distinct threads sampled on it."""

    @property
    def windows(self) -> int:
        """The windows it was sampled in."""

    @property
    def overlap_windows(self) -> int:
        """Of those, the windows with two or more threads on it."""

    @property
    def cycles(self) -> int:
        """The sum of the sampled calls' time stamp ticks."""

    @property
    def median_cycles(self) -> int:
        """The median ticks of one sampled call."""


@dataclass(frozen=True, slots=True)
class Verdict:
    """A run's named objects, sorted into findings and the rest.

    Attributes:
        findings: The objects whose counters are fought over, costliest first.
        uncontended: Named objects that were shared but stayed under the thresholds.
        short_lived: Addresses that passed the same thresholds but have no object to
            speak for them, so they have a type at most and no name.
        thresholds: The thresholds that were applied.
        baseline: What the costs were measured against.
    """

    findings: tuple[Resolved, ...]
    uncontended: tuple[Resolved, ...]
    short_lived: tuple[Unnamed, ...]
    thresholds: Thresholds
    baseline: Baseline


def baseline(snapshot: Snapshot) -> Baseline:
    """Read a run's baseline from what the tap measured.

    Args:
        snapshot: What the tap saw, taken after it stopped.

    Returns:
        The calibration, the threads' CPU time in ticks, the sampling rate and the
        tick rate.
    """
    return Baseline(
        uncontended=snapshot["uncontended_cycles"],
        timer=snapshot["timer_cycles"],
        cpu_ticks=snapshot["cpu_seconds"] * snapshot["ticks_per_second"],
        rate=snapshot["rate"],
        ticks_per_second=snapshot["ticks_per_second"],
    )


def overlap(found: Sampled) -> float:
    """Work out how often two or more threads were on an object at once.

    Args:
        found: The object.

    Returns:
        The share of the windows it was sampled in that had two or more threads on
        it, from 0 to 1; 0 when it was never sampled.
    """
    return found.overlap_windows / found.windows if found.windows else 0.0


def mean_ticks(found: Sampled) -> float:
    """Work out what one sampled drop on an object took, on average.

    The mean, not the median: with two threads on an object most drops still cost what
    they cost alone, and the contention is in the slow ones (DESIGN.md §4.3). A drop
    the scheduler interrupted counts only the timing's own ticks, so a preemption
    can't pass for contention.

    Args:
        found: The object.

    Returns:
        Time stamp ticks per sampled drop, the timing included as in the uncontended
        figure; 0 when it was never sampled.
    """
    return found.cycles / found.samples if found.samples else 0.0


def cost_ratio(found: Sampled, baseline: Baseline) -> float:
    """Set an object's average drop against the uncontended one.

    Args:
        found: The object.
        baseline: The run's calibration.

    Returns:
        How many times the uncontended cost a drop took on average; 0 when there is
        no calibration to compare with.
    """
    return mean_ticks(found) / baseline.uncontended if baseline.uncontended > 0 else 0.0


def estimated_ticks(found: Sampled, baseline: Baseline) -> float:
    """Estimate the time all threads spent dropping references to an object.

    The sampled calls' ticks, less what the timing added to each, times the sampling
    rate. It leaves out the references being taken and the stalls the bouncing cache
    line causes in the caller, so it is a lower bound.

    Args:
        found: The object.
        baseline: The run's calibration and sampling rate.

    Returns:
        Time stamp ticks; never negative.
    """
    return max(found.cycles - found.samples * baseline.timer, 0) * baseline.rate


def share(found: Sampled, baseline: Baseline) -> float:
    """Work out the share of the threads' CPU time that went to dropping references to it.

    Args:
        found: The object.
        baseline: The run's calibration, sampling rate and CPU time.

    Returns:
        `estimated_ticks` over the threads' CPU time, a lower bound; 0 when the CPU
        time isn't known.
    """
    return estimated_ticks(found, baseline) / baseline.cpu_ticks if baseline.cpu_ticks > 0 else 0.0


def is_shared(found: Sampled, thresholds: Thresholds = DEFAULT) -> bool:
    """Say whether an object was sampled often enough, from enough threads, to count.

    Args:
        found: The object.
        thresholds: What it has to pass.

    Returns:
        True when it passes the sample and thread thresholds. Whether the threads
        fought over it is `is_finding`'s to say.
    """
    return found.samples >= thresholds.min_samples and found.threads >= thresholds.min_threads


def is_finding(found: Sampled, baseline: Baseline, thresholds: Thresholds = DEFAULT) -> bool:
    """Say whether an object's counter is fought over, not merely shared.

    Args:
        found: The object.
        baseline: What its cost is measured against.
        thresholds: What it has to pass.

    Returns:
        True when it was sampled often enough, from enough threads, the threads were
        on it at the same time in enough of its windows, a drop cost enough times the
        uncontended cost, and the drops took enough of the threads' CPU time.
    """
    return (
        is_shared(found, thresholds)
        and overlap(found) >= thresholds.min_overlap
        and cost_ratio(found, baseline) >= thresholds.min_cost_ratio
        and share(found, baseline) >= thresholds.min_share
    )


def judge(
    objects: Iterable[Resolved],
    unnamed: Iterable[Unnamed],
    baseline: Baseline,
    thresholds: Thresholds = DEFAULT,
) -> Verdict:
    """Sort a run's objects into findings and the rest.

    Findings are ordered by the time the drops on them took, not by how many there
    were: a count says an object is shared, the time says it hurts.

    Args:
        objects: The named objects.
        unnamed: The addresses with no object to name.
        baseline: What the costs are measured against.
        thresholds: What an object has to pass.

    Returns:
        The findings, costliest first; the named objects that were shared but didn't
        pass; and the unnamed addresses that passed the same thresholds, costliest first.
    """
    objects = list(objects)
    findings = [found for found in objects if is_finding(found, baseline, thresholds)]
    findings.sort(
        key=lambda found: (-estimated_ticks(found, baseline), -found.samples, found.address)
    )
    return Verdict(
        findings=tuple(findings),
        uncontended=tuple(
            found
            for found in objects
            if is_shared(found, thresholds) and not is_finding(found, baseline, thresholds)
        ),
        short_lived=tuple(
            sorted(
                (entry for entry in unnamed if is_finding(entry, baseline, thresholds)),
                key=lambda entry: (-estimated_ticks(entry, baseline), -entry.samples),
            )
        ),
        thresholds=thresholds,
        baseline=baseline,
    )
