"""Decide which named objects are findings, and in what order (DESIGN.md §4.3).

Sharing is not contention: an object many threads reach is only a finding when the
threads were on it at the same time, often enough to trust. The thresholds here are
the starting values; the two that need a calibrated baseline (the cost ratio and the
share of CPU time) join them when the calibration does.
"""

from collections.abc import Iterable
from dataclasses import dataclass

from stinter.resolve import Resolved, Unnamed

MIN_SAMPLES = 200
"""Sampled calls an object needs: enough to trust its numbers."""

MIN_THREADS = 2
"""Distinct threads that must have been sampled on it."""

MIN_OVERLAP = 0.20
"""The share of its windows in which two or more threads must have been sampled on it."""


@dataclass(frozen=True, slots=True)
class Thresholds:
    """What an object has to pass to be a finding.

    Attributes:
        min_samples: Sampled calls on it.
        min_threads: Distinct threads sampled on it.
        min_overlap: The share of its windows with two or more threads on it.
    """

    min_samples: int = MIN_SAMPLES
    min_threads: int = MIN_THREADS
    min_overlap: float = MIN_OVERLAP


DEFAULT = Thresholds()
"""The thresholds a run applies unless told otherwise."""


@dataclass(frozen=True, slots=True)
class Verdict:
    """A run's named objects, sorted into findings and the rest.

    Attributes:
        findings: The objects whose counters are fought over, costliest first.
        uncontended: Named objects that were shared but stayed under the thresholds.
        short_lived: Addresses sampled enough to matter that were never pinned, so
            they have a type at most and no name.
        thresholds: The thresholds that were applied.
    """

    findings: tuple[Resolved, ...]
    uncontended: tuple[Resolved, ...]
    short_lived: tuple[Unnamed, ...]
    thresholds: Thresholds


def overlap(found: Resolved) -> float:
    """Work out how often two or more threads were on an object at once.

    Args:
        found: The object.

    Returns:
        The share of the windows it was sampled in that had two or more threads on
        it, from 0 to 1; 0 when it was never sampled.
    """
    return found.overlap_windows / found.windows if found.windows else 0.0


def is_finding(found: Resolved, thresholds: Thresholds = DEFAULT) -> bool:
    """Say whether an object's counter is fought over, not merely shared.

    Args:
        found: The object.
        thresholds: What it has to pass.

    Returns:
        True when it was sampled often enough, from enough threads, and the threads
        were on it at the same time in enough of its windows.
    """
    return (
        found.samples >= thresholds.min_samples
        and found.threads >= thresholds.min_threads
        and overlap(found) >= thresholds.min_overlap
    )


def judge(
    objects: Iterable[Resolved],
    unnamed: Iterable[Unnamed],
    thresholds: Thresholds = DEFAULT,
) -> Verdict:
    """Sort a run's objects into findings and the rest.

    Findings are ordered by the time the sampled calls on them took, not by how many
    calls there were: a count says an object is shared, the time says it hurts.

    Args:
        objects: The named objects.
        unnamed: The addresses that were never pinned.
        thresholds: What an object has to pass.

    Returns:
        The findings, costliest first; the named objects that didn't pass; and the
        unnamed addresses that were sampled enough, from enough threads, to have been
        candidates.
    """
    objects = list(objects)
    findings = [found for found in objects if is_finding(found, thresholds)]
    findings.sort(key=lambda found: (-found.cycles, -found.samples, found.address))
    return Verdict(
        findings=tuple(findings),
        uncontended=tuple(found for found in objects if not is_finding(found, thresholds)),
        short_lived=tuple(
            entry
            for entry in unnamed
            if entry.samples >= thresholds.min_samples and entry.threads >= thresholds.min_threads
        ),
        thresholds=thresholds,
    )
