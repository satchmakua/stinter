//! Calibration: what a shared decrement costs here when nobody else is on the object.
//!
//! The sampler times each sampled call with two reads of the time stamp counter. At
//! start the same two reads go around 100,000 calls on an object only the calling
//! thread touches. The median is this machine's *uncontended* cost in the sampler's own
//! units, so a sampled object's median can be set against it (DESIGN.md §4.3).
//!
//! The two reads are also timed with nothing between them. That is what the timing
//! itself adds to every sample, and the cost estimate takes it back out, so "at least"
//! in the report stays true.

use std::arch::x86_64::_rdtsc;
use std::sync::atomic::{AtomicIsize, Ordering};

use crate::offsets::{OB_REF_SHARED, ONE_SHARED_REFERENCE};

/// How many decrements the calibration times (DESIGN.md §4.3).
pub const CALLS: usize = 100_000;

/// What the calibration measured, in time stamp ticks.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Calibration {
    /// The median of one uncontended decrement, timed the way a sample is.
    pub uncontended: u32,
    /// The median of the timing alone: two reads of the counter with nothing between.
    pub timer: u32,
    /// How many decrements were timed.
    pub calls: u32,
}

/// The median of the costs; 0 for none. Reorders the slice.
fn median(costs: &mut [u32]) -> u32 {
    if costs.is_empty() {
        return 0;
    }
    let middle = costs.len() / 2;
    *costs.select_nth_unstable(middle).1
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
) -> Calibration {
    // SAFETY: `ob_ref_shared` is an atomic word at a fixed offset in the header of the
    // live object the caller vouches for.
    let shared = unsafe { &*object.add(OB_REF_SHARED).cast::<AtomicIsize>() };
    let mut costs = Vec::with_capacity(calls);
    for _ in 0..calls {
        shared.fetch_add(ONE_SHARED_REFERENCE, Ordering::SeqCst);
        // SAFETY: reading the time stamp counter has no preconditions.
        let before = unsafe { _rdtsc() };
        decrement(object);
        // SAFETY: as above.
        let after = unsafe { _rdtsc() };
        costs.push(u32::try_from(after.wrapping_sub(before)).unwrap_or(u32::MAX));
    }
    let uncontended = median(&mut costs);

    costs.clear();
    for _ in 0..calls {
        // SAFETY: as above.
        let before = unsafe { _rdtsc() };
        // SAFETY: as above.
        let after = unsafe { _rdtsc() };
        costs.push(u32::try_from(after.wrapping_sub(before)).unwrap_or(u32::MAX));
    }
    Calibration {
        uncontended,
        timer: median(&mut costs),
        calls: u32::try_from(calls).unwrap_or(u32::MAX),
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
        let calibration = unsafe { measure(drop_one, header.as_mut_ptr().cast(), 10_000) };
        assert_eq!(header[2], 5 << 2);
        assert_eq!(calibration.calls, 10_000);
    }

    #[test]
    fn a_call_costs_more_than_the_timing_alone() {
        let mut header = [0u64; 4];
        // SAFETY: as in the test above.
        let calibration = unsafe { measure(drop_one, header.as_mut_ptr().cast(), 20_000) };
        assert!(calibration.timer > 0, "{calibration:?}");
        assert!(
            calibration.uncontended >= calibration.timer,
            "{calibration:?}"
        );
    }

    #[test]
    fn the_median_is_the_middle_cost() {
        assert_eq!(median(&mut []), 0);
        assert_eq!(median(&mut [7]), 7);
        assert_eq!(median(&mut [90, 10, 30, 20, 4000]), 30);
    }
}
