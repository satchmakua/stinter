//! The hot list: the object addresses the collector wants kept alive.
//!
//! An address goes on the list once it has been sampled often enough, from enough
//! threads, to be worth naming in a report. The next sampled call on that address takes
//! one reference to the object, at a moment when the caller still holds its own, so the
//! object is certainly alive. From then on the tap holds a real reference, and the
//! address can be turned back into the object when the report is written
//! (DESIGN.md §4.4). Nothing else ever turns an address into an object.
//!
//! The list is read on the sampled path, so looking an address up takes no lock and
//! allocates nothing: it is a fixed table of atomic words that only ever fills.

use std::sync::atomic::{AtomicU8, AtomicUsize, Ordering};

/// The most addresses the list holds.
pub const CAPACITY: usize = 256;

/// The table's size: a power of two, four times [`CAPACITY`], so a lookup finds an
/// empty slot within a few steps.
const SLOTS: usize = 1024;

/// A listed address nobody has pinned yet.
const WAITING: u8 = 0;
/// A listed address some thread took a reference to.
const PINNED: u8 = 1;
/// A pinned address whose reference has been handed on by [`HotList::take_pinned`].
const TAKEN: u8 = 2;

/// The addresses waiting to be pinned, and the ones that have been.
#[derive(Debug)]
pub struct HotList {
    /// An address, or 0 for an empty slot. A slot is written once and never cleared.
    slots: Box<[AtomicUsize]>,
    /// Each slot's state: [`WAITING`], [`PINNED`] or [`TAKEN`].
    states: Box<[AtomicU8]>,
    /// How many slots are filled.
    len: AtomicUsize,
}

impl Default for HotList {
    fn default() -> Self {
        Self::new()
    }
}

/// Where the search for `address` starts.
fn first_slot(address: usize) -> usize {
    // Objects are 16-byte aligned; the multiplier spreads what is left.
    ((address >> 4).wrapping_mul(0x9e37_79b9_7f4a_7c15) >> 40) & (SLOTS - 1)
}

impl HotList {
    /// An empty list.
    #[must_use]
    pub fn new() -> Self {
        Self {
            slots: (0..SLOTS).map(|_| AtomicUsize::new(0)).collect(),
            states: (0..SLOTS).map(|_| AtomicU8::new(WAITING)).collect(),
            len: AtomicUsize::new(0),
        }
    }

    /// How many addresses are listed.
    #[must_use]
    pub fn len(&self) -> usize {
        self.len.load(Ordering::Relaxed)
    }

    /// Whether no address is listed.
    #[must_use]
    pub fn is_empty(&self) -> bool {
        self.len() == 0
    }

    /// The slot holding `address`, if it is listed.
    fn find(&self, address: usize) -> Option<usize> {
        let mut slot = first_slot(address);
        for _ in 0..SLOTS {
            match self.slots[slot].load(Ordering::Acquire) {
                0 => return None,
                found if found == address => return Some(slot),
                _ => slot = (slot + 1) & (SLOTS - 1),
            }
        }
        None
    }

    /// Lists `address` for pinning. Returns false when it is 0, already listed, or the
    /// list is full.
    pub fn insert(&self, address: usize) -> bool {
        if address == 0 || self.len() >= CAPACITY {
            return false;
        }
        let mut slot = first_slot(address);
        for _ in 0..SLOTS {
            match self.slots[slot].compare_exchange(0, address, Ordering::AcqRel, Ordering::Acquire)
            {
                Ok(_) => {
                    self.len.fetch_add(1, Ordering::Relaxed);
                    return true;
                }
                Err(found) if found == address => return false,
                Err(_) => slot = (slot + 1) & (SLOTS - 1),
            }
        }
        false
    }

    /// Claims the right to pin `address`: true for exactly one caller, once, if the
    /// address is listed and not yet pinned. The caller must then take the reference.
    ///
    /// Safe on the sampled path: a few atomic loads and at most one compare-and-swap.
    pub fn claim(&self, address: usize) -> bool {
        if self.is_empty() {
            return false;
        }
        self.find(address).is_some_and(|slot| {
            self.states[slot]
                .compare_exchange(WAITING, PINNED, Ordering::AcqRel, Ordering::Relaxed)
                .is_ok()
        })
    }

    /// Hands over every pinned address that hasn't been handed over before. Each comes
    /// with the one reference the pin took; whoever receives it must release it.
    #[must_use]
    pub fn take_pinned(&self) -> Vec<usize> {
        let mut taken = Vec::new();
        for (slot, state) in self.states.iter().enumerate() {
            if state
                .compare_exchange(PINNED, TAKEN, Ordering::AcqRel, Ordering::Relaxed)
                .is_ok()
            {
                taken.push(self.slots[slot].load(Ordering::Acquire));
            }
        }
        taken
    }
}

#[cfg(test)]
mod tests {
    use std::sync::atomic::AtomicUsize;
    use std::thread;

    use super::*;

    #[test]
    fn an_address_is_pinned_once_and_handed_over_once() {
        let list = HotList::new();
        assert!(list.is_empty());
        assert!(!list.claim(0x1000));

        assert!(list.insert(0x1000));
        assert!(!list.insert(0x1000));
        assert!(!list.insert(0));
        assert_eq!(list.len(), 1);

        // Listed but not pinned: nothing to hand over.
        assert!(list.take_pinned().is_empty());
        assert!(!list.claim(0x2000));
        assert!(list.claim(0x1000));
        assert!(!list.claim(0x1000));
        assert_eq!(list.take_pinned(), [0x1000]);
        assert!(list.take_pinned().is_empty());
        assert!(!list.claim(0x1000));
    }

    #[test]
    fn the_list_stops_at_its_capacity() {
        let list = HotList::new();
        for index in 1..=CAPACITY {
            assert!(list.insert(index * 16));
        }
        assert!(!list.insert((CAPACITY + 1) * 16));
        assert_eq!(list.len(), CAPACITY);
        for index in 1..=CAPACITY {
            assert!(list.claim(index * 16));
        }
        let mut taken = list.take_pinned();
        taken.sort_unstable();
        assert_eq!(
            taken,
            (1..=CAPACITY).map(|index| index * 16).collect::<Vec<_>>()
        );
    }

    #[test]
    fn many_threads_claim_each_address_exactly_once() {
        let list = HotList::new();
        let addresses: Vec<usize> = (1..=100).map(|index| index * 0x40).collect();
        for &address in &addresses {
            assert!(list.insert(address));
        }
        let claims = AtomicUsize::new(0);
        thread::scope(|scope| {
            for _ in 0..8 {
                scope.spawn(|| {
                    for &address in &addresses {
                        if list.claim(address) {
                            claims.fetch_add(1, Ordering::Relaxed);
                        }
                    }
                });
            }
        });
        assert_eq!(claims.load(Ordering::Relaxed), addresses.len());
        assert_eq!(list.take_pinned().len(), addresses.len());
    }
}
