//! Per-thread ring buffers: where a sampled call leaves its record.
//!
//! Each profiled thread writes to its own ring and the collector thread reads all of
//! them, so every ring has one producer and one consumer and needs no lock. A full ring
//! drops the sample and counts it (DESIGN.md §4.2).
//!
//! All the rings are reserved in one mapping when the tap starts. A thread taking its
//! ring is one compare-and-swap, so nothing on a profiled thread allocates.

use std::ptr;
use std::sync::atomic::{AtomicU32, AtomicU64, Ordering};

/// One sampled call to `_Py_DecRefShared`. 56 bytes; written only by its own thread.
#[repr(C)]
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct Sample {
    /// The `PyObject*` being released.
    pub obj: u64,
    /// `obj->ob_type`, read before the call.
    pub ty: u64,
    /// The current Python frame's code object, or 0 outside Python code.
    pub code: u64,
    /// The offset of that frame's current instruction in its bytecode, in bytes, or
    /// `u64::MAX` when it couldn't be worked out.
    pub instr: u64,
    /// The return address: which C function dropped the reference.
    pub caller: u64,
    /// The time stamp counter at entry.
    pub tsc: u64,
    /// Time stamp ticks spent inside the real `_Py_DecRefShared`.
    pub cycles: u32,
    /// The OS thread id.
    pub tid: u32,
}

const _: () = assert!(size_of::<Sample>() == 56);

/// Records per ring in the running tap: 65,536, which is 3.5 MiB a thread.
pub const CAPACITY: usize = 1 << 16;

/// Rings reserved when the tap starts: the most threads that can be sampled at once.
/// Threads beyond that run unsampled and their would-be samples are counted as dropped.
pub const MAX_RINGS: usize = 128;

/// Keeps what the producer writes and what the consumer writes on different cache lines,
/// so the tap's own bookkeeping never bounces a line between a worker and the collector.
#[repr(align(128))]
#[derive(Debug, Default)]
struct OwnLine<T>(T);

/// One thread's ring: a single producer (the owning thread) and a single consumer.
#[derive(Debug)]
pub struct Ring {
    /// Records written so far; only the owning thread stores to it.
    head: OwnLine<AtomicU64>,
    /// Samples the owning thread couldn't write because the ring was full.
    dropped: OwnLine<AtomicU64>,
    /// Records read so far; only the consumer stores to it.
    tail: OwnLine<AtomicU64>,
    /// The owning thread's id, or 0 while the ring is free.
    owner: AtomicU32,
    /// The records, `mask + 1` of them.
    records: *mut Sample,
    /// The capacity minus one; the capacity is a power of two.
    mask: u64,
}

// SAFETY: `records` points into the pool's mapping, which lives as long as the pool.
// Every access to it goes through `push` (the one producer) and `drain` (the one
// consumer), which touch disjoint records, published through the atomic head and tail.
unsafe impl Send for Ring {}
// SAFETY: as above; the type's contract is one producer and one consumer.
unsafe impl Sync for Ring {}

impl Ring {
    /// Writes one record, or counts a drop if the consumer has fallen a whole ring behind.
    ///
    /// # Safety
    ///
    /// Only the thread that owns this ring (see [`Pool::claim`]) may call this, and
    /// never from two places at once: it is the ring's single producer.
    pub unsafe fn push(&self, sample: Sample) {
        let head = self.head.0.load(Ordering::Relaxed);
        let tail = self.tail.0.load(Ordering::Acquire);
        if head.wrapping_sub(tail) > self.mask {
            self.dropped.0.fetch_add(1, Ordering::Relaxed);
            return;
        }
        // SAFETY: the index is masked into the ring, and the slot is past the consumer's
        // tail, so only this producer touches it until the new head is published.
        unsafe { self.records.add((head & self.mask) as usize).write(sample) };
        self.head.0.store(head.wrapping_add(1), Ordering::Release);
    }

    /// Hands every unread record to `visit`, oldest first, and marks them read.
    ///
    /// # Safety
    ///
    /// Only one thread may drain a ring at a time: it is the ring's single consumer.
    pub unsafe fn drain(&self, mut visit: impl FnMut(&Sample)) -> u64 {
        let tail = self.tail.0.load(Ordering::Relaxed);
        let head = self.head.0.load(Ordering::Acquire);
        let mut index = tail;
        while index != head {
            // SAFETY: records in tail..head were fully written before the producer
            // published `head`, and the producer won't reuse them until `tail` moves.
            visit(unsafe { &*self.records.add((index & self.mask) as usize) });
            index = index.wrapping_add(1);
        }
        self.tail.0.store(head, Ordering::Release);
        head.wrapping_sub(tail)
    }

    /// The samples this ring's thread dropped because the ring was full.
    #[must_use]
    pub fn dropped(&self) -> u64 {
        self.dropped.0.load(Ordering::Relaxed)
    }

    /// The id of the thread that owns this ring, or 0 if it is free.
    #[must_use]
    pub fn owner(&self) -> u32 {
        self.owner.load(Ordering::Relaxed)
    }
}

/// Every ring the tap will ever hand out, reserved in one mapping.
#[derive(Debug)]
pub struct Pool {
    rings: Box<[Ring]>,
    memory: *mut libc::c_void,
    memory_len: usize,
}

// SAFETY: the mapping is owned by the pool and only reached through its rings, whose
// own contract covers concurrent use.
unsafe impl Send for Pool {}
// SAFETY: as above.
unsafe impl Sync for Pool {}

impl Pool {
    /// Reserves `rings` rings of `capacity` records each.
    ///
    /// The memory is reserved, not committed: a ring costs nothing until its thread
    /// writes to it.
    ///
    /// # Errors
    ///
    /// The `errno` from `mmap` if the system won't reserve the address space.
    ///
    /// # Panics
    ///
    /// If `capacity` isn't a power of two, or the total size overflows.
    pub fn new(rings: usize, capacity: usize) -> Result<Self, i32> {
        assert!(
            capacity.is_power_of_two(),
            "ring capacity must be a power of two"
        );
        let memory_len = rings
            .checked_mul(capacity)
            .and_then(|records| records.checked_mul(size_of::<Sample>()))
            .expect("ring pool size overflows");
        // SAFETY: an anonymous private mapping with no address hint touches nothing that
        // exists; the result is checked against MAP_FAILED before use.
        let memory = unsafe {
            libc::mmap(
                ptr::null_mut(),
                memory_len.max(1),
                libc::PROT_READ | libc::PROT_WRITE,
                libc::MAP_PRIVATE | libc::MAP_ANONYMOUS | libc::MAP_NORESERVE,
                -1,
                0,
            )
        };
        if memory == libc::MAP_FAILED {
            return Err(std::io::Error::last_os_error().raw_os_error().unwrap_or(0));
        }
        let first = memory.cast::<Sample>();
        let rings = (0..rings)
            .map(|index| Ring {
                head: OwnLine::default(),
                dropped: OwnLine::default(),
                tail: OwnLine::default(),
                owner: AtomicU32::new(0),
                // SAFETY: `index * capacity` records is inside the mapping just made,
                // which holds `rings * capacity` of them.
                records: unsafe { first.add(index * capacity) },
                mask: capacity as u64 - 1,
            })
            .collect();
        Ok(Self {
            rings,
            memory,
            memory_len: memory_len.max(1),
        })
    }

    /// Takes a free ring for the calling thread: one compare-and-swap per ring tried,
    /// no allocation and no lock.
    ///
    /// Returns `None` when every ring is taken.
    #[must_use]
    pub fn claim(&self, tid: u32) -> Option<&Ring> {
        self.rings.iter().find(|ring| {
            ring.owner
                .compare_exchange(0, tid, Ordering::AcqRel, Ordering::Relaxed)
                .is_ok()
        })
    }

    /// Every ring, taken or free. A free ring may still hold unread records from the
    /// thread that last owned it.
    #[must_use]
    pub fn rings(&self) -> &[Ring] {
        &self.rings
    }

    /// Frees the rings whose owning thread no longer exists, so new threads can take them.
    ///
    /// Call it right after draining: a freed ring's next owner continues the same
    /// counters, so nothing unread is lost either way.
    pub fn release_dead(&self, is_alive: impl Fn(u32) -> bool) {
        for ring in &self.rings {
            let owner = ring.owner();
            if owner != 0 && !is_alive(owner) {
                ring.owner.store(0, Ordering::Release);
            }
        }
    }

    /// The samples dropped by every ring because it was full.
    #[must_use]
    pub fn dropped(&self) -> u64 {
        self.rings.iter().map(Ring::dropped).sum()
    }
}

impl Drop for Pool {
    fn drop(&mut self) {
        // SAFETY: the mapping is the one `new` made, with the same length, and dropping
        // the pool means no ring (and so no pointer into it) is left.
        unsafe { libc::munmap(self.memory, self.memory_len) };
    }
}

#[cfg(test)]
mod tests {
    use std::thread;

    use super::*;

    fn sample(obj: u64) -> Sample {
        Sample {
            obj,
            ..Sample::default()
        }
    }

    fn drained(ring: &Ring) -> Vec<u64> {
        let mut seen = Vec::new();
        // SAFETY: each test drains from one thread at a time.
        unsafe { ring.drain(|record| seen.push(record.obj)) };
        seen
    }

    #[test]
    fn records_come_out_in_the_order_they_went_in() {
        let pool = Pool::new(1, 8).unwrap();
        let ring = pool.claim(7).unwrap();
        for obj in 1..=5 {
            // SAFETY: this test thread is the ring's only producer.
            unsafe { ring.push(sample(obj)) };
        }
        assert_eq!(drained(ring), [1, 2, 3, 4, 5]);
        assert!(drained(ring).is_empty());
        assert_eq!(ring.dropped(), 0);
    }

    #[test]
    fn a_full_ring_drops_and_counts() {
        let pool = Pool::new(1, 4).unwrap();
        let ring = pool.claim(7).unwrap();
        for obj in 1..=6 {
            // SAFETY: this test thread is the ring's only producer.
            unsafe { ring.push(sample(obj)) };
        }
        assert_eq!(ring.dropped(), 2);
        assert_eq!(drained(ring), [1, 2, 3, 4]);
        // Drained, so there is room again, and the indices wrap around the ring.
        for obj in 7..=9 {
            // SAFETY: as above.
            unsafe { ring.push(sample(obj)) };
        }
        assert_eq!(drained(ring), [7, 8, 9]);
        assert_eq!(pool.dropped(), 2);
    }

    #[test]
    fn each_thread_claims_its_own_ring_until_none_are_left() {
        let pool = Pool::new(2, 4).unwrap();
        let first = pool.claim(11).unwrap();
        let second = pool.claim(12).unwrap();
        assert!(!ptr::eq(first, second));
        assert_eq!((first.owner(), second.owner()), (11, 12));
        assert!(pool.claim(13).is_none());
    }

    #[test]
    fn a_dead_threads_ring_is_handed_out_again() {
        let pool = Pool::new(1, 4).unwrap();
        let ring = pool.claim(11).unwrap();
        // SAFETY: this test thread is the ring's only producer.
        unsafe { ring.push(sample(1)) };
        pool.release_dead(|tid| tid != 11);
        let again = pool.claim(12).unwrap();
        assert!(ptr::eq(ring, again));
        // What the dead thread left unread is still there for the collector.
        assert_eq!(drained(again), [1]);
    }

    #[test]
    fn one_producer_and_one_consumer_lose_nothing() {
        const RECORDS: u64 = 200_000;
        let pool = Pool::new(1, 64).unwrap();
        let ring = pool.claim(7).unwrap();
        let mut seen = 0;
        let mut next = 1;
        thread::scope(|scope| {
            scope.spawn(|| {
                let mut obj = 1;
                while obj <= RECORDS {
                    let before = ring.dropped();
                    // SAFETY: this spawned thread is the ring's only producer.
                    unsafe { ring.push(sample(obj)) };
                    // A drop means the ring was full: try the same record again.
                    if ring.dropped() == before {
                        obj += 1;
                    } else {
                        thread::yield_now();
                    }
                }
            });
            while next <= RECORDS {
                // SAFETY: this thread is the ring's only consumer.
                unsafe {
                    ring.drain(|record| {
                        assert_eq!(record.obj, next);
                        next += 1;
                        seen += 1;
                    });
                }
            }
        });
        assert_eq!(seen, RECORDS);
    }
}
