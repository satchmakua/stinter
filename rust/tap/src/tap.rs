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

use crate::calibrate::{self, Calibration};
use crate::collector::{CEILING, Site, Tables};
use crate::hook::{self, State};
use crate::hot::HotList;
use crate::offsets::{Layout, TABLE_BYTES};
use crate::patch::install::{self, CodePages, Patch, Planned, Prepared};
use crate::ring::{CAPACITY, MAX_RINGS, Pool};
use crate::scan::{self, Scan, Unread};
use crate::symbols::{file_of, symbol_address, symbol_size};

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
    /// Samples that took longer than [`CEILING`], so the thread lost its processor
    /// partway; they count as calls, and their time is left out.
    pub preempted: u64,
    /// How many object addresses are tracked.
    pub tracked: usize,
    /// How many distinct threads were sampled at least once.
    pub threads: usize,
    /// What an uncontended decrement and the timing itself cost here; zeroes if the
    /// tap never started.
    pub calibration: Calibration,
    /// The CPU time every thread of the process used, together, from start to stop (or
    /// to now, while running), in seconds.
    pub cpu_seconds: f64,
    /// How many time stamp ticks one second is, measured over the same span.
    pub ticks_per_second: f64,
    /// The most sampled objects, most first.
    pub objects: Vec<ObjectRow>,
}

/// The clocks the cost figures need, read together.
#[derive(Debug, Clone, Copy)]
struct Clocks {
    /// The CPU time of every thread of the process, in seconds.
    cpu: f64,
    /// A steady wall clock, in seconds.
    wall: f64,
    /// The time stamp counter.
    tsc: u64,
}

impl Clocks {
    /// Reads all three now.
    fn now() -> Self {
        let read = |clock| {
            let mut time = libc::timespec {
                tv_sec: 0,
                tv_nsec: 0,
            };
            // SAFETY: `time` is a valid timespec to write to, and both clocks named
            // below exist on every Linux this builds for.
            unsafe { libc::clock_gettime(clock, &raw mut time) };
            time.tv_sec as f64 + time.tv_nsec as f64 / 1e9
        };
        Self {
            cpu: read(libc::CLOCK_PROCESS_CPUTIME_ID),
            wall: read(libc::CLOCK_MONOTONIC),
            tsc: crate::clock::ticks(),
        }
    }

    /// The CPU seconds used since `began`, and the ticks one second took over that span.
    fn since(self, began: Self) -> (f64, f64) {
        let wall = self.wall - began.wall;
        let ticks = self.tsc.wrapping_sub(began.tsc) as f64;
        (
            (self.cpu - began.cpu).max(0.0),
            if wall > 0.0 { ticks / wall } else { 0.0 },
        )
    }
}

/// Where the tap is in its one life.
enum Stage {
    Never,
    Running {
        stop: Arc<AtomicBool>,
        collector: JoinHandle<()>,
        rate: u32,
        calibration: Calibration,
        began: Clocks,
        _patch: Patch,
    },
    Stopped {
        rate: u32,
        calibration: Calibration,
        cpu_seconds: f64,
        ticks_per_second: f64,
        _patch: Patch,
    },
}

static STAGE: Mutex<Stage> = Mutex::new(Stage::Never);
static TABLES: LazyLock<Mutex<Tables>> = LazyLock::new(Mutex::default);

/// Whether the collector puts addresses on the hot list. Off with [`Pin::Never`].
static PINNING: AtomicBool = AtomicBool::new(true);

/// Which of the objects sampled often from several threads the tap keeps alive until
/// [`take_pinned`] hands them over (DESIGN.md §4.4).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Pin {
    /// None. The tap takes no reference to anything.
    Never,
    /// Only objects a pin can't change the behaviour of: those with a flag set in
    /// their shared count field, which therefore never reads zero.
    Harmless,
    /// All of them. An object with no flag set may then be read by the interpreter's
    /// lock-free paths where it wasn't before, so the program can run differently.
    Any,
}

fn lock<T>(mutex: &Mutex<T>) -> MutexGuard<'_, T> {
    // A panic elsewhere doesn't make the numbers wrong; keep serving them.
    mutex.lock().unwrap_or_else(PoisonError::into_inner)
}

/// Threads in the process that are not the program's: none, except in a build made to
/// run under qemu-user (the `emulated` feature), which has one helper thread of its own
/// that never runs the program's code.
const HELPER_THREADS: usize = if cfg!(feature = "emulated") { 1 } else { 0 };

/// How many threads this process has, from the kernel's list.
fn thread_count() -> Option<usize> {
    Some(fs::read_dir("/proc/self/task").ok()?.count())
}

/// How many of `threads` are the program's own.
fn program_threads(threads: usize) -> usize {
    threads.saturating_sub(HELPER_THREADS)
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

/// The [`CEILING`] in time stamp ticks at this tick rate; 0, no ceiling, when the rate
/// is unknown.
fn ceiling_ticks(ticks_per_second: f64) -> u32 {
    let ticks = CEILING.as_secs_f64() * ticks_per_second;
    if ticks >= 1.0 {
        // The cast saturates at u32::MAX, which is what an absurd rate deserves.
        ticks as u32
    } else {
        0
    }
}

/// A calibrated figure as the whole ticks the collector adds up; a mean under half a
/// tick is none.
fn whole_ticks(ticks: f64) -> u32 {
    // The cast saturates, and a calibrated figure is never negative.
    ticks.round() as u32
}

/// The interpreter internals the tap needs, each found and checked (DESIGN.md §6.6).
struct Internals {
    /// Where `_Py_DecRefShared` starts.
    target: usize,
    /// How many bytes long it is.
    size: usize,
    /// `PyThreadState_GetUnchecked`.
    thread_state: usize,
    /// `PyCode_Type`.
    code_type: usize,
    /// Where the frame fields are, from the interpreter's own table.
    layout: Layout,
}

impl Internals {
    /// Looks every internal up and checks the debug-offsets table.
    ///
    /// # Errors
    ///
    /// A sentence naming the first one that is missing or not as expected.
    fn find() -> Result<Self, String> {
        let missing = |name: &str| format!("this interpreter doesn't export {name}");
        let target = symbol_address(HOOK_TARGET).ok_or_else(|| missing(HOOK_TARGET))?;
        let size = symbol_size(target)
            .ok_or_else(|| format!("the size of {HOOK_TARGET} isn't in the symbol table"))?;
        let thread_state = symbol_address("PyThreadState_GetUnchecked")
            .ok_or_else(|| missing("PyThreadState_GetUnchecked"))?;
        let code_type = symbol_address("PyCode_Type").ok_or_else(|| missing("PyCode_Type"))?;
        let runtime = symbol_address("_PyRuntime").ok_or_else(|| missing("_PyRuntime"))?;
        // SAFETY: `_PyRuntime` is the interpreter's runtime state, a static far larger
        // than the table at its start, readable for the life of the process.
        let table = unsafe { std::slice::from_raw_parts(runtime as *const u8, TABLE_BYTES) };
        let layout = Layout::read(table).map_err(|mismatch| mismatch.to_string())?;
        Ok(Self {
            target,
            size,
            thread_state,
            code_type,
            layout,
        })
    }
}

/// Why [`start`] won't patch when [`install::code_pages`] couldn't find out.
const CODE_PAGES_UNTRIED: &str = "the interpreter's file can't be opened and mapped again, \
     so changing its code can't be tried on a copy first";

/// Why the tap won't patch on a system that refused to change a copy of the code.
fn code_pages_refusal(step: &str, errno: i32) -> String {
    format!(
        "this system won't let a program change its own code: making a page of it {step} \
         failed (errno {errno}), so a security policy forbids it"
    )
}

/// What the timer reads on this machine, timed the way `start` times it.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct Timer {
    /// How many ticks the counter makes in a second.
    pub ticks_per_second: f64,
    /// The ticks an uncontended decrement takes, and the timing alone.
    pub calibration: Calibration,
}

/// What [`examine`] found: everything [`start`] checks, with nothing changed.
#[derive(Debug, Clone, PartialEq)]
pub struct Examination {
    /// How many threads the process has that are the program's, or None when the
    /// kernel's list can't be read. The patch needs exactly one.
    pub threads: Option<usize>,
    /// The first interpreter internal that is missing or not as expected, if any.
    pub internals: Option<String>,
    /// The patch as it would be written, or why it can't be. None when the internals
    /// already ruled it out.
    pub patch: Option<Result<Planned, String>>,
    /// Whether the system lets a page of the interpreter's code be changed.
    pub code_pages: CodePages,
    /// The timer, when the function could be found to time.
    pub timer: Option<Timer>,
    /// The functions of the interpreter's file that hold a copy of the decrement the
    /// hook can't see, or why the file wasn't read (DESIGN.md §9). None when it wasn't
    /// looked for, because an internal is missing.
    pub inline: Option<Result<Scan, Unread>>,
}

/// Checks everything [`start`] checks and works the patch out, and writes nothing: the
/// nearby page is built, read back and unmapped, and the function is never touched.
///
/// The uncontended decrement is timed on `probe` through the function itself, which is
/// still as the interpreter built it; `probe`'s count ends where it began. Without a
/// `probe` nothing is timed: the caller has found that an object's shared count isn't
/// where the decrement would change it.
///
/// # Errors
///
/// A sentence when the tap has already been started in this process: the function is
/// patched by then, and there is no untouched interpreter left to look at.
///
/// # Safety
///
/// As for [`start`]: `probe`, if there is one, must be a live free-threaded Python
/// object that the caller holds a reference to for the whole call and that no other
/// thread can reach.
pub unsafe fn examine(probe: Option<*mut u8>) -> Result<Examination, String> {
    let stage = lock(&STAGE);
    if !matches!(*stage, Stage::Never) {
        return Err("the tap has already been started once in this process".into());
    }
    let threads = thread_count().map(program_threads);
    let internals = match Internals::find() {
        Ok(internals) => internals,
        Err(problem) => {
            return Ok(Examination {
                threads,
                internals: Some(problem),
                patch: None,
                code_pages: CodePages::Unknown,
                timer: None,
                inline: None,
            });
        }
    };
    // SAFETY: `target` is the start of `_Py_DecRefShared` and `size` is its length from
    // the symbol table, so the body is that many readable bytes.
    let patch = match unsafe { Prepared::new(internals.target, internals.size, hook::address()) } {
        Ok(prepared) => {
            let planned = prepared.planned().map_err(|refusal| refusal.to_string());
            prepared.discard();
            planned
        }
        Err(refusal) => Err(refusal.to_string()),
    };
    // SAFETY: the address is `_Py_DecRefShared`, unpatched: a C function that takes an
    // object and returns nothing, so whatever the return register holds is ignored.
    let decrement =
        unsafe { std::mem::transmute::<usize, extern "C" fn(*mut u8) -> u64>(internals.target) };
    let timer = probe.map(|probe| {
        let began = Clocks::now();
        // SAFETY: the caller vouches for `probe`, and `decrement` is the interpreter's
        // own `_Py_DecRefShared`.
        let costs = unsafe { calibrate::measure(decrement, probe, calibrate::CALLS) };
        let (_, ticks_per_second) = Clocks::now().since(began);
        Timer {
            ticks_per_second,
            calibration: costs.calibration(ceiling_ticks(ticks_per_second)),
        }
    });
    Ok(Examination {
        threads,
        internals: None,
        patch: Some(patch),
        code_pages: install::code_pages(internals.target),
        timer,
        inline: Some(
            file_of(internals.target)
                .ok_or(Unread::NoFile)
                .and_then(|path| scan::scan_file(&path)),
        ),
    })
}

/// Runs in the child after `fork`: the child has no collector thread, so it records
/// nothing (DESIGN.md §6.7).
extern "C" fn in_forked_child() {
    hook::set_active(false);
}

/// Starts sampling calls to `_Py_DecRefShared`, 1 in `rate`.
///
/// Must be called while the process has one thread, before the program starts its own.
/// `pin` says which of the objects sampled often from several threads are kept alive
/// until [`take_pinned`] hands them over (DESIGN.md §4.4).
///
/// Once every check has passed and before the patch is written, the uncontended cost
/// of a decrement is timed on `probe` (DESIGN.md §4.3); its count ends where it began.
///
/// # Errors
///
/// A sentence saying why the tap can't start: it already ran in this process, another
/// thread exists, an interpreter internal isn't where it is expected, the system
/// forbids changing code, or the entry can't be patched. Nothing in the process is
/// changed in that case.
///
/// # Safety
///
/// `probe` must be a live free-threaded Python object that the caller holds a
/// reference to for the whole call and that no other thread can reach.
pub unsafe fn start(rate: u32, pin: Pin, probe: *mut u8) -> Result<(), String> {
    let mut stage = lock(&STAGE);
    if !matches!(*stage, Stage::Never) {
        return Err("the tap has already been started once in this process".into());
    }
    if !(1..=MAX_RATE).contains(&rate) {
        return Err(format!(
            "the sampling rate must be between 1 and {MAX_RATE}, not {rate}"
        ));
    }
    match thread_count().map(program_threads) {
        Some(1) => {}
        Some(threads) => {
            return Err(format!(
                "{threads} threads are already running, and the interpreter can only be \
                 patched while there is one"
            ));
        }
        None => return Err("can't count this process's threads (no /proc/self/task)".into()),
    }

    let Internals {
        target,
        size,
        thread_state,
        code_type,
        layout,
    } = Internals::find()?;
    // The patch writes to the function's page and then makes it executable again. A
    // system that forbids the second step would leave the interpreter with a page it
    // can't run, so it is tried on a copy first, and a page that can't be tried isn't
    // patched (DESIGN.md §6.7).
    match install::code_pages(target) {
        CodePages::Changeable => {}
        CodePages::Refused { step, errno } => return Err(code_pages_refusal(step, errno)),
        CodePages::Unknown => return Err(CODE_PAGES_UNTRIED.into()),
    }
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
    PINNING.store(pin != Pin::Never, Ordering::Relaxed);
    hook::set_pin_any(pin == Pin::Any);
    if hook::arm(state, prepared.original(), prepared.call()).is_err() {
        prepared.discard();
        return Err("the hook was already armed in this process".into());
    }
    let decrement =
        hook::original().ok_or_else(|| String::from("the hook lost the original function"))?;
    let began = Clocks::now();
    // SAFETY: the caller vouches for `probe`, and `decrement` is the function's
    // displaced entry in the trampoline, which runs `_Py_DecRefShared` in full. The
    // patch isn't written yet, so the hook doesn't see these calls.
    let costs = unsafe { calibrate::measure(decrement, probe, calibrate::CALLS) };
    let (_, ticks_per_second) = Clocks::now().since(began);
    let ceiling = ceiling_ticks(ticks_per_second);
    let calibration = costs.calibration(ceiling);
    lock(&TABLES).set_ceiling(ceiling, whole_ticks(calibration.timer));
    // SAFETY: this is the only thread (checked above), so nothing else can be running
    // the function's first bytes; and this code is in the tap's library, not in the
    // interpreter's page.
    let patch = unsafe { prepared.commit() }
        .map_err(|refusal| format!("{HOOK_TARGET} can't be patched: {refusal}"))?;

    // SAFETY: the handler is a plain function that only stores to an atomic.
    unsafe { libc::pthread_atfork(None, None, Some(in_forked_child)) };
    hook::set_active(true);
    let stop = Arc::new(AtomicBool::new(false));
    let spawned = {
        let stop = Arc::clone(&stop);
        thread::Builder::new()
            .name("stinter-collector".into())
            .spawn(move || {
                if let Some(state) = hook::state() {
                    collect(state, &stop);
                }
            })
    };
    let collector = match spawned {
        Ok(collector) => collector,
        Err(problem) => {
            hook::set_active(false);
            // SAFETY: no thread was started, so this is still the only one and nothing
            // else can be running the function's first bytes.
            let restored = unsafe { patch.remove() };
            let left = match restored {
                Ok(()) => String::new(),
                Err(refusal) => format!(", and {HOOK_TARGET} can't be put back: {refusal}"),
            };
            return Err(format!("can't start the collector thread: {problem}{left}"));
        }
    };
    *stage = Stage::Running {
        stop,
        collector,
        rate,
        calibration,
        began: Clocks::now(),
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
    // Looked at before it is taken: a tap that has stopped stays stopped.
    if !matches!(*stage, Stage::Running { .. }) {
        return false;
    }
    let Stage::Running {
        stop,
        collector,
        rate,
        calibration,
        began,
        _patch,
    } = std::mem::replace(&mut *stage, Stage::Never)
    else {
        return false;
    };
    hook::set_active(false);
    let (cpu_seconds, ticks_per_second) = Clocks::now().since(began);
    stop.store(true, Ordering::Relaxed);
    // A collector that panicked has nothing more to give; the tables hold the rest.
    let _ = collector.join();
    // Samples written between the collector's last drain and now.
    if let Some(state) = hook::state() {
        drain(&state.pool, &state.hot);
    }
    *stage = Stage::Stopped {
        rate,
        calibration,
        cpu_seconds,
        ticks_per_second,
        _patch,
    };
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
    let never = Calibration {
        uncontended: 0.0,
        timer: 0.0,
        calls: 0,
    };
    let (rate, running, calibration, (cpu_seconds, ticks_per_second)) = match &*lock(&STAGE) {
        Stage::Never => (0, false, never, (0.0, 0.0)),
        Stage::Running {
            rate,
            calibration,
            began,
            ..
        } => (*rate, true, *calibration, Clocks::now().since(*began)),
        Stage::Stopped {
            rate,
            calibration,
            cpu_seconds,
            ticks_per_second,
            ..
        } => (
            *rate,
            false,
            *calibration,
            (*cpu_seconds, *ticks_per_second),
        ),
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
        preempted: tables.preempted,
        tracked: tables.len(),
        threads: tables.threads.len(),
        calibration,
        cpu_seconds,
        ticks_per_second,
        objects,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn outside_python_the_tap_refuses_and_changes_nothing() {
        // The test binary has several threads and no interpreter: either is a refusal,
        // and both come before the probe is touched.
        let mut probe = [0u64; 4];
        // SAFETY: the buffer is shaped like an object header and only this test sees it.
        let reason =
            unsafe { start(DEFAULT_RATE, Pin::Harmless, probe.as_mut_ptr().cast()) }.unwrap_err();
        assert_eq!(probe, [0; 4]);
        assert!(
            reason.contains("threads are already running") || reason.contains("doesn't export"),
            "{reason}"
        );
        assert!(!stop());
        let snapshot = snapshot(10);
        assert_eq!((snapshot.rate, snapshot.running), (0, false));
        assert_eq!((snapshot.calibration.calls, snapshot.cpu_seconds), (0, 0.0));
        assert!(take_pinned().is_empty());
    }

    #[test]
    fn a_rate_out_of_range_is_refused() {
        let mut probe = [0u64; 4];
        for rate in [0, MAX_RATE + 1] {
            // SAFETY: as in the test above; a refused rate never reaches the probe.
            let reason =
                unsafe { start(rate, Pin::Harmless, probe.as_mut_ptr().cast()) }.unwrap_err();
            assert!(reason.contains("sampling rate must be between"), "{reason}");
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

    #[test]
    fn the_ceiling_is_fifty_microseconds_of_ticks() {
        assert_eq!(ceiling_ticks(2.4e9), 120_000);
        assert_eq!(ceiling_ticks(0.0), 0);
        assert_eq!(ceiling_ticks(1e30), u32::MAX);
        assert_eq!(whole_ticks(24.0), 24);
        assert_eq!(whole_ticks(0.3), 0);
        assert_eq!(whole_ticks(0.6), 1);
    }

    #[test]
    fn a_forbidden_code_change_is_refused_in_words() {
        let refusal = code_pages_refusal("executable again after writing to it", 13);
        assert_eq!(
            refusal,
            "this system won't let a program change its own code: making a page of it \
             executable again after writing to it failed (errno 13), so a security policy \
             forbids it"
        );
    }

    #[test]
    fn every_thread_is_the_programs_unless_built_for_an_emulator() {
        let helpers = usize::from(cfg!(feature = "emulated"));
        assert_eq!(HELPER_THREADS, helpers);
        assert_eq!(program_threads(3), 3 - helpers);
        assert_eq!(program_threads(0), 0);
    }

    #[test]
    fn the_clocks_measure_a_span() {
        let began = Clocks::now();
        // Burn a little CPU so every clock moves.
        let mut sum = 0u64;
        for step in 0..2_000_000u64 {
            sum = sum.wrapping_add(std::hint::black_box(step));
        }
        std::hint::black_box(sum);
        let (cpu_seconds, ticks_per_second) = Clocks::now().since(began);
        assert!(cpu_seconds >= 0.0);
        // Any processor this runs on counts faster than a million ticks a second.
        assert!(ticks_per_second > 1e6, "{ticks_per_second}");
        // A span of no time has no rate to give.
        assert_eq!(began.since(began), (0.0, 0.0));
    }
}
