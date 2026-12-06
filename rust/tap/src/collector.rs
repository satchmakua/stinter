//! The collector's tables: what the samples add up to, per object.
//!
//! The collector thread drains every ring every 10 ms into these tables. It is Rust
//! only and never touches Python (DESIGN.md §4.2). This module is the arithmetic, kept
//! free of threads and clocks so it can be tested with plain values; the thread that
//! drives it lives with the rest of the running tap.
//!
//! For each object address the tables keep the sampled calls, the threads, the cost in
//! time stamp ticks, the windows it appeared in and how many of those had two or more
//! threads on it, and where the calls came from (DESIGN.md §4.3). They also say when an
//! address has earned a place on the hot list (DESIGN.md §4.4).

use std::collections::{HashMap, HashSet};
use std::time::Duration;

use crate::ring::Sample;

/// The longest a sampled call can take and still be counted as time spent dropping the
/// reference.
///
/// The time stamp counter keeps running while a thread is off its processor, so a call
/// the scheduler preempted is timed with the other threads' slices in it, and a handful
/// of those can make an object's share of the CPU time read over 100% (DESIGN.md §4.3).
/// A contended drop on R1 at 16 threads takes about 0.6 µs on average, and a preempted
/// thread is off its processor for at least the scheduler's base slice, milliseconds, so
/// a call longer than this lost its processor partway and its time says nothing about
/// the object.
pub const CEILING: Duration = Duration::from_micros(50);

/// The most distinct threads remembered per object.
pub const MAX_THREADS: usize = 256;

/// The most distinct call sites remembered per object.
pub const MAX_SITES: usize = 64;

/// The most per-call costs kept per object for its median.
pub const MAX_COSTS: usize = 512;

/// The most object addresses tracked. Samples of further addresses are counted in
/// [`Tables::untracked`] and otherwise ignored.
pub const MAX_OBJECTS: usize = 1 << 20;

/// Sampled calls an address needs before it is worth pinning: `MIN_SAMPLES` in
/// DESIGN.md §4.3, enough to trust its numbers.
pub const HOT_SAMPLES: u64 = 200;

/// Distinct threads an address needs before it is worth pinning.
pub const HOT_THREADS: usize = 2;

/// The most addresses ever reported as hot: the hot list's capacity.
pub const MAX_HOT: usize = crate::hot::CAPACITY;

/// Where a sampled call came from.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub struct Site {
    /// The Python frame's code object, or 0.
    pub code: u64,
    /// The offset of that frame's current instruction in its bytecode, in bytes.
    pub instr: u64,
    /// The C return address.
    pub caller: u64,
}

/// What one call site adds up to for one object.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct SiteStats {
    /// Sampled calls from this site.
    pub count: u64,
    /// Which threads made them: bit `n` stands for entry `n` of the object's
    /// [`ObjectStats::threads`].
    pub threads: [u64; MAX_THREADS / 64],
}

impl SiteStats {
    /// How many distinct threads were sampled at this site.
    #[must_use]
    pub fn thread_count(&self) -> u32 {
        self.threads.iter().map(|word| word.count_ones()).sum()
    }
}

/// Everything known about one object address.
#[derive(Debug, Clone, Default)]
pub struct ObjectStats {
    /// Sampled calls on this address.
    pub samples: u64,
    /// The type pointer the most recent sample saw.
    pub ty: u64,
    /// The threads that were sampled on it, at most [`MAX_THREADS`].
    pub threads: Vec<u32>,
    /// The sum of the sampled calls' time stamp ticks.
    pub cycles: u64,
    /// A uniform sample of the per-call ticks, at most [`MAX_COSTS`], for the median.
    costs: Vec<u32>,
    /// Windows in which it was sampled at least once.
    pub windows: u64,
    /// Of those, the windows in which two or more threads were sampled on it.
    pub overlap_windows: u64,
    /// What each call site adds up to, at most [`MAX_SITES`] sites.
    pub sites: HashMap<Site, SiteStats>,
    /// Whether two samples of this address saw different types: the address was freed
    /// and given to another object, so its numbers belong to more than one.
    pub reused: bool,
    /// Whether it has been reported as hot.
    hot: bool,
    /// The window it was last sampled in, plus one; 0 means never.
    last_window: u64,
    /// The first thread sampled on it in that window.
    window_thread: u32,
    /// Whether that window already counts as an overlap.
    window_overlapped: bool,
}

impl ObjectStats {
    /// The median of the kept per-call costs, in time stamp ticks; 0 with no samples.
    #[must_use]
    pub fn median_cycles(&self) -> u32 {
        if self.costs.is_empty() {
            return 0;
        }
        let mut costs = self.costs.clone();
        let middle = costs.len() / 2;
        *costs.select_nth_unstable(middle).1
    }
}

/// The per-object tables, and the window the collector is in.
#[derive(Debug, Default)]
pub struct Tables {
    objects: HashMap<u64, ObjectStats>,
    /// The current window's number, starting at 1 after the first [`Tables::begin_window`].
    window: u64,
    /// Every sample added.
    pub samples: u64,
    /// Samples ignored because [`MAX_OBJECTS`] addresses were already tracked.
    pub untracked: u64,
    /// Every thread that was sampled at least once, on any object.
    pub threads: HashSet<u32>,
    /// State of the generator that picks which costs to keep.
    random: u64,
    /// Addresses that passed the hot thresholds since [`Tables::take_heated`] last ran.
    heated: Vec<u64>,
    /// How many addresses have ever been reported as hot.
    hot: usize,
    /// The [`CEILING`] in time stamp ticks; 0 until [`Tables::set_ceiling`] sets it, and
    /// then nothing is too long.
    ceiling: u32,
    /// What a sample over the ceiling adds to its object's ticks: the timing's own cost.
    timer: u32,
    /// Samples that took longer than the ceiling, whose time was left out.
    pub preempted: u64,
}

impl Tables {
    /// Starts the next window. The collector calls it before each drain, so one drain
    /// is one window.
    pub fn begin_window(&mut self) {
        self.window += 1;
    }

    /// Sets how long a sampled call may take, in ticks, and what the timing alone costs.
    ///
    /// A longer sample still counts as a call from its thread, in its window, at its
    /// site, but its time is left out: it adds `timer` to the object's ticks, which the
    /// cost estimate takes back out of every sample (DESIGN.md §4.3), and nothing to the
    /// costs the median is drawn from. So the estimate stays a lower bound.
    pub fn set_ceiling(&mut self, ceiling: u32, timer: u32) {
        self.ceiling = ceiling;
        self.timer = timer;
    }

    /// Adds one sample to its object's row.
    pub fn add(&mut self, sample: &Sample) {
        self.samples += 1;
        self.threads.insert(sample.tid);
        let tracked = self.objects.len();
        let stats = match self.objects.get_mut(&sample.obj) {
            Some(stats) => stats,
            None if tracked >= MAX_OBJECTS => {
                self.untracked += 1;
                return;
            }
            None => self.objects.entry(sample.obj).or_default(),
        };
        if stats.samples > 0 && stats.ty != sample.ty {
            stats.reused = true;
        }
        stats.samples += 1;
        stats.ty = sample.ty;
        let timed = self.ceiling == 0 || sample.cycles <= self.ceiling;
        if timed {
            stats.cycles += u64::from(sample.cycles);
        } else {
            self.preempted += 1;
            stats.cycles += u64::from(self.timer);
        }
        let thread = stats
            .threads
            .iter()
            .position(|&tid| tid == sample.tid)
            .or_else(|| {
                (stats.threads.len() < MAX_THREADS).then(|| {
                    stats.threads.push(sample.tid);
                    stats.threads.len() - 1
                })
            });
        if !stats.hot
            && self.hot < MAX_HOT
            && stats.samples >= HOT_SAMPLES
            && stats.threads.len() >= HOT_THREADS
        {
            stats.hot = true;
            self.hot += 1;
            self.heated.push(sample.obj);
        }

        // Keep a uniform sample of the costs (reservoir sampling), so the median stays
        // honest however many calls there are.
        if !timed {
            // Not a cost: see `set_ceiling`.
        } else if stats.costs.len() < MAX_COSTS {
            stats.costs.push(sample.cycles);
        } else {
            // xorshift64*: cheap, and good enough to pick a slot.
            self.random ^= self.random >> 12;
            self.random ^= self.random << 25;
            self.random ^= self.random >> 27;
            self.random = self.random.wrapping_add(0x9e37_79b9_7f4a_7c15);
            let slot = (self.random.wrapping_mul(0x2545_f491_4f6c_dd1d) % stats.samples) as usize;
            if slot < MAX_COSTS {
                stats.costs[slot] = sample.cycles;
            }
        }

        if stats.last_window != self.window {
            stats.last_window = self.window;
            stats.windows += 1;
            stats.window_thread = sample.tid;
            stats.window_overlapped = false;
        } else if !stats.window_overlapped && stats.window_thread != sample.tid {
            stats.window_overlapped = true;
            stats.overlap_windows += 1;
        }

        let site = Site {
            code: sample.code,
            instr: sample.instr,
            caller: sample.caller,
        };
        let known = stats.sites.contains_key(&site);
        let at_site = if known || stats.sites.len() < MAX_SITES {
            Some(stats.sites.entry(site).or_default())
        } else {
            None
        };
        if let Some(at_site) = at_site {
            at_site.count += 1;
            if let Some(thread) = thread {
                at_site.threads[thread / 64] |= 1 << (thread % 64);
            }
        }
    }

    /// The addresses that became hot since the last call: sampled [`HOT_SAMPLES`] times
    /// from [`HOT_THREADS`] threads or more. Each address is reported once, and at most
    /// [`MAX_HOT`] ever are.
    pub fn take_heated(&mut self) -> Vec<u64> {
        std::mem::take(&mut self.heated)
    }

    /// One object's row, if it was ever sampled.
    #[must_use]
    pub fn object(&self, address: u64) -> Option<&ObjectStats> {
        self.objects.get(&address)
    }

    /// Every tracked address with its row, most sampled first.
    #[must_use]
    pub fn ranked(&self) -> Vec<(u64, &ObjectStats)> {
        let mut rows: Vec<_> = self
            .objects
            .iter()
            .map(|(&address, stats)| (address, stats))
            .collect();
        rows.sort_unstable_by(|a, b| b.1.samples.cmp(&a.1.samples).then(a.0.cmp(&b.0)));
        rows
    }

    /// How many addresses are tracked.
    #[must_use]
    pub fn len(&self) -> usize {
        self.objects.len()
    }

    /// Whether nothing has been sampled.
    #[must_use]
    pub fn is_empty(&self) -> bool {
        self.objects.is_empty()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn sample(obj: u64, tid: u32, cycles: u32) -> Sample {
        Sample {
            obj,
            ty: 0x7000,
            code: 0xc0de,
            instr: 0x10,
            caller: 0xca11,
            tsc: 0,
            cycles,
            tid,
        }
    }

    #[test]
    fn counts_samples_threads_and_cost_per_object() {
        let mut tables = Tables::default();
        tables.begin_window();
        for (obj, tid, cycles) in [(1, 10, 100), (1, 11, 300), (1, 10, 200), (2, 10, 50)] {
            tables.add(&sample(obj, tid, cycles));
        }
        let one = tables.object(1).unwrap();
        assert_eq!((one.samples, one.cycles, one.ty), (3, 600, 0x7000));
        assert_eq!(one.threads, [10, 11]);
        assert_eq!(one.median_cycles(), 200);
        let two = tables.object(2).unwrap();
        assert_eq!((two.samples, two.cycles, two.median_cycles()), (1, 50, 50));
        assert_eq!((tables.samples, tables.untracked, tables.len()), (4, 0, 2));
        assert_eq!(tables.threads, HashSet::from([10, 11]));
        assert!(tables.object(3).is_none());
    }

    #[test]
    fn a_window_overlaps_when_two_threads_are_sampled_in_it() {
        let mut tables = Tables::default();
        // Window 1: two threads. Window 2: one thread, twice. Window 3: nothing.
        // Window 4: three threads, which is still one overlapping window.
        let windows: [&[u32]; 4] = [&[10, 11], &[10, 10], &[], &[10, 11, 12]];
        for threads in windows {
            tables.begin_window();
            for &tid in threads {
                tables.add(&sample(1, tid, 100));
            }
        }
        let stats = tables.object(1).unwrap();
        assert_eq!((stats.windows, stats.overlap_windows), (3, 2));
    }

    #[test]
    fn the_per_thread_control_never_overlaps() {
        // Each thread has its own object: sharing nothing, so no overlap (DESIGN.md §4.3).
        let mut tables = Tables::default();
        for _ in 0..50 {
            tables.begin_window();
            for tid in 10..18 {
                tables.add(&sample(u64::from(tid) * 0x100, tid, 30));
            }
        }
        for (_, stats) in tables.ranked() {
            assert_eq!(
                (stats.threads.len(), stats.windows, stats.overlap_windows),
                (1, 50, 0)
            );
        }
    }

    #[test]
    fn call_sites_are_counted_separately() {
        let mut tables = Tables::default();
        tables.begin_window();
        let mut elsewhere = sample(1, 10, 100);
        elsewhere.instr = 0x20;
        for record in [sample(1, 10, 100), sample(1, 11, 100), elsewhere] {
            tables.add(&record);
        }
        let sites = &tables.object(1).unwrap().sites;
        let both = sites[&Site {
            code: 0xc0de,
            instr: 0x10,
            caller: 0xca11,
        }];
        assert_eq!((both.count, both.thread_count()), (2, 2));
        let one = sites[&Site {
            code: 0xc0de,
            instr: 0x20,
            caller: 0xca11,
        }];
        assert_eq!((one.count, one.thread_count()), (1, 1));
        // Thread 10 is the object's first thread, thread 11 its second.
        assert_eq!((both.threads[0], one.threads[0]), (0b11, 0b01));
    }

    #[test]
    fn an_address_heats_once_after_enough_samples_from_two_threads() {
        let mut tables = Tables::default();
        tables.begin_window();
        // One thread alone never heats an address, however often it is sampled.
        for _ in 0..HOT_SAMPLES * 2 {
            tables.add(&sample(1, 10, 10));
        }
        assert!(tables.take_heated().is_empty());
        // The second thread does, and only once.
        tables.add(&sample(1, 11, 10));
        assert_eq!(tables.take_heated(), [1]);
        tables.add(&sample(1, 11, 10));
        assert!(tables.take_heated().is_empty());

        // Two threads, but too few samples.
        for call in 0..HOT_SAMPLES - 1 {
            tables.add(&sample(2, 10 + (call % 2) as u32, 10));
        }
        assert!(tables.take_heated().is_empty());
        tables.add(&sample(2, 10, 10));
        assert_eq!(tables.take_heated(), [2]);
    }

    #[test]
    fn no_more_addresses_heat_than_the_hot_list_holds() {
        let mut tables = Tables::default();
        tables.begin_window();
        for address in 1..=(MAX_HOT as u64 + 10) {
            for call in 0..HOT_SAMPLES {
                tables.add(&sample(address, 10 + (call % 2) as u32, 10));
            }
        }
        assert_eq!(tables.take_heated().len(), MAX_HOT);
    }

    #[test]
    fn a_change_of_type_marks_the_address_as_reused() {
        let mut tables = Tables::default();
        tables.begin_window();
        tables.add(&sample(1, 10, 10));
        tables.add(&sample(1, 10, 10));
        assert!(!tables.object(1).unwrap().reused);
        let mut other = sample(1, 10, 10);
        other.ty = 0x8000;
        tables.add(&other);
        assert!(tables.object(1).unwrap().reused);
    }

    #[test]
    fn the_median_holds_past_the_kept_costs() {
        let mut tables = Tables::default();
        tables.begin_window();
        // 100,000 calls: nine in ten cost 40 ticks, one in ten costs 4,000.
        for call in 0..100_000u32 {
            tables.add(&sample(1, 10, if call % 10 == 0 { 4000 } else { 40 }));
        }
        let stats = tables.object(1).unwrap();
        assert_eq!(stats.samples, 100_000);
        assert_eq!(stats.costs.len(), MAX_COSTS);
        assert_eq!(stats.median_cycles(), 40);
        // The kept costs are a fair sample: about a tenth are the expensive ones.
        let expensive = stats.costs.iter().filter(|&&cost| cost == 4000).count();
        assert!((20..=90).contains(&expensive), "{expensive} of {MAX_COSTS}");
    }

    #[test]
    fn a_sample_over_the_ceiling_is_a_call_whose_time_is_left_out() {
        let mut tables = Tables::default();
        tables.begin_window();
        // No ceiling yet: every sample's time counts.
        tables.add(&sample(1, 10, 5_000_000));
        assert_eq!(tables.object(1).unwrap().cycles, 5_000_000);

        tables.set_ceiling(1000, 24);
        for (tid, cycles) in [(10, 100), (11, 1000), (11, 1001), (12, 9_000_000)] {
            tables.add(&sample(2, tid, cycles));
        }
        let stats = tables.object(2).unwrap();
        // Counted as calls from their threads; their time is the timer's.
        assert_eq!((stats.samples, stats.threads.len()), (4, 3));
        assert_eq!(stats.cycles, 100 + 1000 + 24 + 24);
        assert_eq!(stats.costs, [100, 1000]);
        assert_eq!(stats.overlap_windows, 1);
        assert_eq!(tables.preempted, 2);
    }

    #[test]
    fn ranked_puts_the_most_sampled_first() {
        let mut tables = Tables::default();
        tables.begin_window();
        for obj in [3, 1, 3, 2, 3, 2] {
            tables.add(&sample(obj, 10, 10));
        }
        let order: Vec<u64> = tables
            .ranked()
            .iter()
            .map(|&(address, _)| address)
            .collect();
        assert_eq!(order, [3, 2, 1]);
    }
}
