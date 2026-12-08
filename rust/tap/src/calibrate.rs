//! Calibration: what a shared decrement costs here when nobody else is on the object.
//!
//! The sampler times each sampled call with two reads of the tick counter. At
//! start the same two reads go around 100,000 calls on an object only the calling
//! thread touches. What those typically read is this machine's *uncontended* cost in the
//! sampler's own units, so a sampled object's cost can be set against it (DESIGN.md §4.3).
//!
//! The two reads are also timed with nothing between them. That is what the timing
//! itself adds to every sample, and the cost estimate takes it back out, so "at least"
//! in the report stays true.
//!
//! "Typically" depends on the counter. On x86-64 one decrement is many ticks, and the
//! figure is the median. On aarch64 the counter's rate is the machine's own, and a tick
//! can be longer than the call it times; most timings then read 0 and a median says
//! nothing. The figure there is the mean, a fraction of a tick, which a counter that
//! coarse still gets right over 100,000 calls.

use std::sync::atomic::{AtomicIsize, Ordering};

use crate::clock::ticks;
use crate::offsets::{OB_REF_SHARED, ONE_SHARED_REFERENCE};

/// How many decrements the calibration times (DESIGN.md §4.3).
pub const CALLS: usize = 100_000;

/// What the calibration measured, in ticks of [`crate::clock`]'s counter.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct Calibration {
    /// What one uncontended decrement typically reads, timed the way a sample is: the
    /// median on x86-64, the mean on aarch64.
    pub uncontended: f64,
    /// What the timing alone typically reads: two reads of the counter with nothing
    /// between, summed up the same way.
    pub timer: f64,
    /// How many decrements were timed.
    pub calls: u32,
}

/// Every timing the calibration took, before any is summed up.
///
/// They are kept apart from [`Calibration`] because the mean leaves out the timings
/// over the sampler's ceiling, and the ceiling is a number of ticks that is only known
/// once the calibration's own run has shown how fast the counter ticks.
#[derive(Debug)]
pub struct Costs {
    /// One timing per decrement.
    decrements: Vec<u32>,
    /// One timing per pair of reads with nothing between them.
    timings: Vec<u32>,
}

impl Costs {
    /// Sums the timings up.
    ///
    /// `ceiling` is the longest a timing may be, in ticks, before it counts as one the
    /// scheduler interrupted; 0 is no ceiling. It applies to the mean only: a median
    /// doesn't move for a few long timings.
    #[must_use]
    pub fn calibration(mut self, ceiling: u32) -> Calibration {
        Calibration {
            uncontended: typical(&mut self.decrements, ceiling),
            timer: typical(&mut self.timings, ceiling),
            calls: u32::try_from(self.decrements.len()).unwrap_or(u32::MAX),
        }
    }
}

/// What one of the costs typically is on this processor: the median where the counter
/// is fine enough for one, the mean on aarch64 (see the module's notes).
fn typical(costs: &mut [u32], ceiling: u32) -> f64 {
    if cfg!(target_arch = "aarch64") {
        mean(costs, ceiling)
    } else {
        f64::from(median(costs))
    }
}

/// The median of the costs; 0 for none. Reorders the slice.
fn median(costs: &mut [u32]) -> u32 {
    if costs.is_empty() {
        return 0;
    }
    let middle = costs.len() / 2;
    *costs.select_nth_unstable(middle).1
}

/// The mean of the costs at or under `ceiling`; of all of them when `ceiling` is 0, and
/// 0 for none.
///
/// A timing over the ceiling is one the scheduler interrupted. The sampler leaves those
/// out of an object's time too, so the two means are taken the same way.
fn mean(costs: &[u32], ceiling: u32) -> f64 {
    let (sum, kept) = costs
        .iter()
        .filter(|&&cost| ceiling == 0 || cost <= ceiling)
        .fold((0_u64, 0_u32), |(sum, kept), &cost| {
            (sum + u64::from(cost), kept + 1)
        });
    if kept == 0 {
        return 0.0;
    }
    // A sum of 100,000 timings under the ceiling is far below 2^53, so the conversion
    // is exact.
    sum as f64 / f64::from(kept)
}

/// Times `calls` decrements of `object` through `decrement`, and the timing itself.
///
/// Before each call it takes one reference the way a thread that doesn't own the object
/// does, one atomic add to the shared count, so the call always has a reference to drop
/// and the count ends where it began.
///
/// # Safety
///
/// `object` must be a live free-threaded Python object that no other thread touches
/// during the call, with the caller holding a reference to it throughout, so no
/// decrement here can be its last. `decrement` must be the interpreter's
/// `_Py_DecRefShared`, or behave like it: take the object and subtract one shared
/// reference.
#[must_use]
pub unsafe fn measure(
    decrement: extern "C" fn(*mut u8) -> u64,
    object: *mut u8,
    calls: usize,
) -> Costs {
    // SAFETY: `ob_ref_shared` is an atomic word at a fixed offset in the header of the
    // live object the caller vouches for.
    let shared = unsafe { &*object.add(OB_REF_SHARED).cast::<AtomicIsize>() };
    let mut decrements = Vec::with_capacity(calls);
    for _ in 0..calls {
        shared.fetch_add(ONE_SHARED_REFERENCE, Ordering::SeqCst);
        let before = ticks();
        decrement(object);
        let after = ticks();
        decrements.push(u32::try_from(after.wrapping_sub(before)).unwrap_or(u32::MAX));
    }

    let mut timings = Vec::with_capacity(calls);
    for _ in 0..calls {
        let before = ticks();
        let after = ticks();
        timings.push(u32::try_from(after.wrapping_sub(before)).unwrap_or(u32::MAX));
    }
    Costs {
        decrements,
        timings,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// What `_Py_DecRefShared` does to an object with references to spare.
    extern "C" fn drop_one(object: *mut u8) -> u64 {
        // SAFETY: the tests pass a buffer at least as large as an object header.
        let shared = unsafe { &*object.add(OB_REF_SHARED).cast::<AtomicIsize>() };
        shared.fetch_sub(ONE_SHARED_REFERENCE, Ordering::SeqCst);
        0
    }

    #[test]
    fn the_object_ends_with_the_count_it_began_with() {
        // Shaped like a header: the shared count is the third word.
        let mut header = [0u64; 4];
        header[2] = 5 << 2;
        // SAFETY: the buffer covers the header, only this thread touches it, and
        // `drop_one` subtracts exactly what `measure` adds.
        let costs = unsafe { measure(drop_one, header.as_mut_ptr().cast(), 10_000) };
        assert_eq!(header[2], 5 << 2);
        assert_eq!(costs.calibration(0).calls, 10_000);
    }

    /// Only where the figures are medians: one step of the counter is the least either
    /// can read there. Which of the two is larger is not asserted. They are timed in
    /// separate loops, and on a counter that moves in steps either can land a step above
    /// the other: a 4-core runner once read 26 for the call and 52 for the timing alone.
    #[cfg(target_arch = "x86_64")]
    #[test]
    fn both_medians_are_at_least_a_step_of_the_counter() {
        let mut header = [0u64; 4];
        // SAFETY: as in the test above.
        let costs = unsafe { measure(drop_one, header.as_mut_ptr().cast(), 20_000) };
        let calibration = costs.calibration(0);
        assert!(calibration.timer > 0.0, "{calibration:?}");
        assert!(calibration.uncontended > 0.0, "{calibration:?}");
    }

    #[test]
    fn the_counter_is_seen_to_move_while_the_calls_run() {
        let mut header = [0u64; 4];
        // SAFETY: as in the test above.
        let costs = unsafe { measure(drop_one, header.as_mut_ptr().cast(), 100_000) };
        // No ceiling: however coarse the counter, 100,000 calls take some ticks, and
        // a good part of them fall inside a timing.
        assert!(mean(&costs.decrements, 0) > 0.0);
        assert!(costs.calibration(0).uncontended > 0.0);
    }

    #[test]
    fn the_mean_leaves_out_what_the_scheduler_interrupted() {
        assert_eq!(mean(&[], 0).to_bits(), 0.0_f64.to_bits());
        assert_eq!(mean(&[0, 0, 1, 0], 0).to_bits(), 0.25_f64.to_bits());
        assert_eq!(mean(&[0, 1, 4000, 1], 0).to_bits(), 1000.5_f64.to_bits());
        assert_eq!(
            mean(&[0, 1, 4000, 1], 100).to_bits(),
            (2.0_f64 / 3.0).to_bits()
        );
        assert_eq!(mean(&[4000, 5000], 100).to_bits(), 0.0_f64.to_bits());
    }

    #[test]
    fn the_median_is_the_middle_cost() {
        assert_eq!(median(&mut []), 0);
        assert_eq!(median(&mut [7]), 7);
        assert_eq!(median(&mut [90, 10, 30, 20, 4000]), 30);
    }
}
