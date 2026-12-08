//! The counter the sampler times with.
//!
//! One read costs a few nanoseconds and makes no system call, so it can sit on either
//! side of a sampled call. Its unit differs by processor: on x86-64 it is the time stamp
//! counter, which ticks at about the processor's clock rate; on aarch64 it is the virtual
//! counter, which ticks at whatever rate the machine's firmware set. Nothing in the tap
//! assumes a rate: the tap measures how many ticks a second holds, and compares a sampled
//! call with an uncontended one timed the same way (DESIGN.md §4.3).

/// Reads the counter.
#[cfg(target_arch = "x86_64")]
#[inline]
#[must_use]
pub fn ticks() -> u64 {
    // SAFETY: reading the time stamp counter has no preconditions.
    unsafe { std::arch::x86_64::_rdtsc() }
}

/// Reads the counter.
#[cfg(target_arch = "aarch64")]
#[inline]
#[must_use]
pub fn ticks() -> u64 {
    let ticks: u64;
    // SAFETY: Linux lets every program read the virtual counter, and the read touches
    // no memory and no flags.
    unsafe {
        std::arch::asm!(
            "mrs {ticks}, cntvct_el0",
            ticks = out(reg) ticks,
            options(nomem, nostack, preserves_flags),
        );
    }
    ticks
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_counter_never_runs_backwards() {
        let mut last = ticks();
        for _ in 0..10_000 {
            let now = ticks();
            assert!(now >= last);
            last = now;
        }
    }
}
