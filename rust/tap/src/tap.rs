//! The running tap: start it, stop it, read what it has seen.
//!
//! [`start`] checks everything DESIGN.md §6.6 lists, patches `_Py_DecRefShared`, and
//! starts the collector thread. If any check fails it changes nothing and says why, and
//! the program runs unprofiled (DESIGN.md §6.7). A process starts the tap at most once.

use std::fs;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, LazyLock, Mutex, MutexGuard, PoisonError};
use std::thread::{self, JoinHandle};
use std::time::Duration;

use crate::collector::{Site, Tables};
use crate::hook::{self, State};
use crate::hot::HotList;
use crate::offsets::{Layout, TABLE_BYTES};
use crate::patch::install::{Patch, Prepared};
use crate::ring::{CAPACITY, MAX_RINGS, Pool};
use crate::symbols::{symbol_address, symbol_size};

/// The function the tap hooks: the shared reference-count decrement.
pub const HOOK_TARGET: &str = "_Py_DecRefShared";

/// The default sampling rate: 1 call in 64 (DESIGN.md §4.2).
pub const DEFAULT_RATE: u32 = 64;

/// The largest sampling rate [`start`] accepts.
pub const MAX_RATE: u32 = 1_000_000;

/// How often the collector drains the rings. One drain is one window.
const WINDOW: Duration = Duration::from_millis(10);

/// How many drains pass between checks for rings whose thread has ended: about a second.
const DRAINS_PER_SWEEP: u32 = 100;

/// One object's row in a [`Snapshot`].
#[derive(Debug, Clone)]
pub struct ObjectRow {
    /// The object's address.
    pub address: u64,
    /// The type pointer the most recent sample saw.
    pub ty: u64,
    /// Sampled calls on this address.
    pub samples: u64,
    /// How many distinct threads were sampled on it.
    pub threads: usize,
    /// The sum of the sampled calls' time stamp ticks.
    pub cycles: u64,
    /// The median time stamp ticks of a sampled call.
    pub median_cycles: u32,
    /// Windows in which it was sampled.
    pub windows: u64,
    /// Of those, the windows in which two or more threads were sampled on it.
    pub overlap_windows: u64,
    /// Whether two samples of this address saw different types, so it stood for more
    /// than one object over the run.
    pub reused: bool,
    /// Where the calls came from, most first.
    pub sites: Vec<SiteRow>,
}

/// One call site in an [`ObjectRow`].
#[derive(Debug, Clone, Copy)]
pub struct SiteRow {
    /// The code object, the instruction's offset in its bytecode, and the C caller.
    pub site: Site,
    /// Sampled calls from this site.
    pub samples: u64,
    /// How many distinct threads made them.
    pub threads: u32,
}

/// What the tap has seen so far.
#[derive(Debug, Clone)]
pub struct Snapshot {
    /// The sampling rate: 1 call in this many, or 0 if the tap never started.
    pub rate: u32,
    /// Whether the tap is recording now.
    pub running: bool,
    /// Every sample collected.
    pub samples: u64,
    /// Samples lost: a ring was full, or no ring was free for the thread.
    pub dropped: u64,
    /// Samples ignored because too many addresses were already tracked.
    pub untracked: u64,
    /// How many object addresses are tracked.
    pub tracked: usize,
    /// How many distinct threads were sampled at least once.
    pub threads: usize,
    /// The most sampled objects, most first.
    pub objects: Vec<ObjectRow>,
}

/// Where the tap is in its one life.
enum Stage {
    Never,
    Running {
        stop: Arc<AtomicBool>,
        collector: JoinHandle<()>,
        rate: u32,
        _patch: Patch,
    },
    Stopped {
        rate: u32,
        _patch: Patch,
    },
}

static STAGE: Mutex<Stage> = Mutex::new(Stage::Never);
static TABLES: LazyLock<Mutex<Tables>> = LazyLock::new(Mutex::default);

/// Whether the collector puts addresses on the hot list. Off with `--no-pin`.
static PINNING: AtomicBool = AtomicBool::new(true);

fn lock<T>(mutex: &Mutex<T>) -> MutexGuard<'_, T> {
    // A panic elsewhere doesn't make the numbers wrong; keep serving them.
    mutex.lock().unwrap_or_else(PoisonError::into_inner)
}

/// How many threads this process has, from the kernel's list.
fn thread_count() -> Option<usize> {
    Some(fs::read_dir("/proc/self/task").ok()?.count())
}

/// Whether a thread of this process with that id still exists.
fn is_alive(tid: u32) -> bool {
    // SAFETY: signal 0 delivers nothing; the call only reports whether the thread exists.
    let result = unsafe { libc::syscall(libc::SYS_tgkill, libc::getpid(), tid, 0) };
    result == 0
}

/// Moves every unread sample into the tables, as one window, and puts the addresses
/// that just became hot on the hot list.
fn drain(pool: &Pool, hot: &HotList) {
    let mut tables = lock(&TABLES);
    tables.begin_window();
    for ring in pool.rings() {
        // SAFETY: rings are drained only here, and only by one thread at a time: the
        // collector while it runs, then `stop` after joining it.
        unsafe { ring.drain(|sample| tables.add(sample)) };
    }
    let heated = tables.take_heated();
    if PINNING.load(Ordering::Relaxed) {
        for address in heated {
            hot.insert(address as usize);
        }
    }
}

/// The collector thread: drain every window until told to stop, then once more.
fn collect(state: &State, stop: &AtomicBool) {
    let mut drains = 0;
    while !stop.load(Ordering::Relaxed) {
        thread::sleep(WINDOW);
        drain(&state.pool, &state.hot);
        drains += 1;
        if drains % DRAINS_PER_SWEEP == 0 {
            state.pool.release_dead(is_alive);
        }
    }
    drain(&state.pool, &state.hot);
}

/// Runs in the child after `fork`: the child has no collector thread, so it records
/// nothing (DESIGN.md §6.7).
extern "C" fn in_forked_child() {
    hook::set_active(false);
}

/// Starts sampling calls to `_Py_DecRefShared`, 1 in `rate`.
///
/// Must be called while the process has one thread, before the program starts its own.
/// With `pin`, objects sampled often from several threads are kept alive until
/// [`take_pinned`] hands them over (DESIGN.md §4.4).
///
/// # Errors
///
/// A sentence saying why the tap can't start: it already ran in this process, another
/// thread exists, an interpreter internal isn't where it is expected, or the entry
/// can't be patched. Nothing in the process is changed in that case.
pub fn start(rate: u32, pin: bool) -> Result<(), String> {
    let mut stage = lock(&STAGE);
    if !matches!(*stage, Stage::Never) {
        return Err("the tap has already been started once in this process".into());
    }
    if !(1..=MAX_RATE).contains(&rate) {
        return Err(format!(
            "the sampling rate must be between 1 and {MAX_RATE}, not {rate}"
        ));
    }
    match thread_count() {
        Some(1) => {}
        Some(threads) => {
            return Err(format!(
                "{threads} threads are already running, and the interpreter can only be \
                 patched while there is one"
            ));
        }
        None => return Err("can't count this process's threads (no /proc/self/task)".into()),
    }

    let missing = |name: &str| format!("this interpreter doesn't export {name}");
    let target = symbol_address(HOOK_TARGET).ok_or_else(|| missing(HOOK_TARGET))?;
    let size = symbol_size(target)
        .ok_or_else(|| format!("the size of {HOOK_TARGET} isn't in the symbol table"))?;
    let thread_state = symbol_address("PyThreadState_GetUnchecked")
        .ok_or_else(|| missing("PyThreadState_GetUnchecked"))?;
    let code_type = symbol_address("PyCode_Type").ok_or_else(|| missing("PyCode_Type"))?;
    let runtime = symbol_address("_PyRuntime").ok_or_else(|| missing("_PyRuntime"))?;
    // SAFETY: `_PyRuntime` is the interpreter's runtime state, a static far larger than
    // the table at its start, readable for the life of the process.
    let table = unsafe { std::slice::from_raw_parts(runtime as *const u8, TABLE_BYTES) };
    let layout = Layout::read(table).map_err(|mismatch| mismatch.to_string())?;
    let pool = Pool::new(MAX_RINGS, CAPACITY)
        .map_err(|errno| format!("can't reserve memory for the sample buffers (errno {errno})"))?;

    // SAFETY: `target` is the start of `_Py_DecRefShared` and `size` is its length from
    // the symbol table, so the body is that many readable bytes.
    let prepared = unsafe { Prepared::new(target, size, hook::address()) }
        .map_err(|refusal| format!("{HOOK_TARGET} can't be patched: {refusal}"))?;
    let state = State {
        layout,
        // SAFETY: the address is `PyThreadState_GetUnchecked`, a C function of no
        // arguments that returns this thread's state pointer or null.
        thread_state: unsafe {
            std::mem::transmute::<usize, extern "C" fn() -> *mut u8>(thread_state)
        },
        code_type: code_type as u64,
        hot: HotList::new(),
        pool,
        countdowns: hook::countdowns(rate),
    };
    PINNING.store(pin, Ordering::Relaxed);
    hook::arm(state, prepared.original())
        .map_err(|_| String::from("the hook was already armed in this process"))?;
    // SAFETY: this is the only thread (checked above), so nothing else can be running
    // the function's first bytes; and this code is in the tap's library, not in the
    // interpreter's page.
    let patch = unsafe { prepared.commit() }
        .map_err(|refusal| format!("{HOOK_TARGET} can't be patched: {refusal}"))?;

    // SAFETY: the handler is a plain function that only stores to an atomic.
    unsafe { libc::pthread_atfork(None, None, Some(in_forked_child)) };
    hook::set_active(true);
    let stop = Arc::new(AtomicBool::new(false));
    let collector = {
        let stop = Arc::clone(&stop);
        thread::Builder::new()
            .name("stinter-collector".into())
            .spawn(move || {
                if let Some(state) = hook::state() {
                    collect(state, &stop);
                }
            })
            .map_err(|problem| {
                hook::set_active(false);
                format!("can't start the collector thread: {problem}")
            })?
    };
    *stage = Stage::Running {
        stop,
        collector,
        rate,
        _patch: patch,
    };
    Ok(())
}

/// Stops recording and collects what is still in the rings.
///
/// The patch stays in place, with the hook passing every call straight through: taking
/// it out would need every other thread stopped. Returns whether the tap was running.
pub fn stop() -> bool {
    let mut stage = lock(&STAGE);
    let Stage::Running {
        stop,
        collector,
        rate,
        _patch,
    } = std::mem::replace(&mut *stage, Stage::Never)
    else {
        return false;
    };
    hook::set_active(false);
    stop.store(true, Ordering::Relaxed);
    // A collector that panicked has nothing more to give; the tables hold the rest.
    let _ = collector.join();
    // Samples written between the collector's last drain and now.
    if let Some(state) = hook::state() {
        drain(&state.pool, &state.hot);
    }
    *stage = Stage::Stopped { rate, _patch };
    true
}

/// Hands over the address of every object pinned since the last call.
///
/// Each address comes with the one reference the pin took: the caller owns it now, and
/// must turn the address into an owned object or release the reference. An object
/// pinned by a sampled call still in flight when this runs is handed over by the next
/// call; if there is none, it simply stays alive until the process ends.
#[must_use]
pub fn take_pinned() -> Vec<usize> {
    hook::state().map_or_else(Vec::new, |state| state.hot.take_pinned())
}

/// Returns what the tap has seen so far: totals, and the `limit` most sampled objects.
#[must_use]
pub fn snapshot(limit: usize) -> Snapshot {
    let (rate, running) = match &*lock(&STAGE) {
        Stage::Never => (0, false),
        Stage::Running { rate, .. } => (*rate, true),
        Stage::Stopped { rate, .. } => (*rate, false),
    };
    let dropped =
        hook::state().map_or(0, |state| state.pool.dropped()) + hook::dropped_without_ring();
    let tables = lock(&TABLES);
    let objects = tables
        .ranked()
        .into_iter()
        .take(limit)
        .map(|(address, stats)| {
            let mut sites: Vec<_> = stats
                .sites
                .iter()
                .map(|(&site, at_site)| SiteRow {
                    site,
                    samples: at_site.count,
                    threads: at_site.thread_count(),
                })
                .collect();
            sites.sort_unstable_by(|a, b| {
                b.samples
                    .cmp(&a.samples)
                    .then(a.site.instr.cmp(&b.site.instr))
                    .then(a.site.caller.cmp(&b.site.caller))
            });
            ObjectRow {
                address,
                ty: stats.ty,
                samples: stats.samples,
                threads: stats.threads.len(),
                cycles: stats.cycles,
                median_cycles: stats.median_cycles(),
                windows: stats.windows,
                overlap_windows: stats.overlap_windows,
                reused: stats.reused,
                sites,
            }
        })
        .collect();
    Snapshot {
        rate,
        running,
        samples: tables.samples,
        dropped,
        untracked: tables.untracked,
        tracked: tables.len(),
        threads: tables.threads.len(),
        objects,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn outside_python_the_tap_refuses_and_changes_nothing() {
        // The test binary has several threads and no interpreter: either is a refusal.
        let reason = start(DEFAULT_RATE, true).unwrap_err();
        assert!(
            reason.contains("threads are already running") || reason.contains("doesn't export"),
            "{reason}"
        );
        assert!(!stop());
        let snapshot = snapshot(10);
        assert_eq!((snapshot.rate, snapshot.running), (0, false));
        assert!(take_pinned().is_empty());
    }

    #[test]
    fn a_rate_out_of_range_is_refused() {
        for rate in [0, MAX_RATE + 1] {
            assert!(
                start(rate, true)
                    .unwrap_err()
                    .contains("sampling rate must be between")
            );
        }
    }

    #[test]
    fn this_thread_is_alive_and_a_made_up_one_is_not() {
        // SAFETY: gettid takes no arguments and cannot fail.
        let me = unsafe { libc::syscall(libc::SYS_gettid) } as u32;
        assert!(is_alive(me));
        assert!(!is_alive(0x3fff_fff0));
        assert!(thread_count().unwrap() >= 1);
    }
}
