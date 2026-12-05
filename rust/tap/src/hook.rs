//! The hook: what every call to the patched `_Py_DecRefShared` runs first (x86-64).
//!
//! The fast path is assembly: take one from this thread's countdown and, unless it hit
//! zero, jump to the original function. It uses no register it doesn't put back, makes
//! no call, and touches one thread-local word (DESIGN.md §4.2).
//!
//! About 1 call in N reaches `sample`, which records the call and runs the original
//! itself, so it can time it. The sampled path saves and restores every register a
//! caller could be keeping a value in (all but `rax`, which carries the function's
//! result back), the vector registers `xmm0` to `xmm15` included:
//! the hooked function is compiled code that never clobbered most of them, and callers
//! inside the interpreter may have been compiled knowing that.
//!
//! Nothing on either path allocates, takes a lock, or runs Python. The thread-local
//! words live in a block declared here in assembly with the *initial-exec* model, so
//! reaching them is one load and never a call into the dynamic linker (which may
//! allocate the first time a thread touches a library's thread-local storage).

use std::arch::global_asm;
use std::arch::x86_64::_rdtsc;
use std::sync::OnceLock;
use std::sync::atomic::{AtomicBool, AtomicU64, AtomicUsize, Ordering};

use crate::offsets::{Layout, OB_TYPE};
use crate::ring::{Pool, Ring, Sample};

/// How many countdown values [`State::countdowns`] holds. A power of two.
pub const COUNTDOWNS: usize = 1024;

/// The countdown a thread is given when sampling is off: far enough away never to
/// arrive.
const NEVER: u64 = 1 << 62;

/// The countdown a thread is given when a sampled call arrives while that thread is
/// already inside one (the original function freed something, which dropped another
/// reference).
const WHILE_BUSY: u64 = 16;

/// This thread's words. The layout is fixed: the assembly decrements `countdown` at
/// offset 0, and reserves 64 bytes.
#[repr(C)]
struct ThreadSlot {
    /// Calls left until the next sample. A new thread starts at 0, which samples.
    countdown: u64,
    /// Non-zero while this thread is inside [`sample`].
    busy: u64,
    /// This thread's ring, or null before its first sample and when none was free.
    ring: *const Ring,
    /// The state of this thread's random number generator; 0 until seeded.
    random: u64,
    /// This thread's OS id; 0 until looked up.
    tid: u32,
}

const _: () = assert!(size_of::<ThreadSlot>() <= 64);

/// What the sampled path needs, set once before the patch is written.
#[derive(Debug)]
pub struct State {
    /// Where the current frame and its code object are (DESIGN.md §6.6).
    pub layout: Layout,
    /// `PyThreadState_GetUnchecked`: this thread's Python thread state, or null.
    pub thread_state: extern "C" fn() -> *mut u8,
    /// The rings threads write their samples to.
    pub pool: Pool,
    /// Countdown lengths to draw from, spread so their average is the sampling rate.
    pub countdowns: Box<[u32; COUNTDOWNS]>,
}

static STATE: OnceLock<State> = OnceLock::new();

/// The address that runs the hooked function as it was. The fast path jumps through it.
static ORIGINAL: AtomicUsize = AtomicUsize::new(0);

/// Whether sampled calls are recorded. Off before start, after stop, and in a forked
/// child.
static ACTIVE: AtomicBool = AtomicBool::new(false);

/// Sampled calls not recorded because every ring was already taken by another thread.
static WITHOUT_RING: AtomicU64 = AtomicU64::new(0);

global_asm!(
    r#"
    .pushsection .tbss.stinter_thread_slot,"awT",@nobits
    .p2align 6
    .type stinter_thread_slot,@object
    .size stinter_thread_slot,64
stinter_thread_slot:
    .zero 64
    .popsection

    .pushsection .text.stinter_hook,"ax",@progbits
    .p2align 4
    .globl stinter_hook
    .hidden stinter_hook
    .type stinter_hook,@function
stinter_hook:
    // Fast path. rax is put back, and nothing else is touched but the flags, which
    // no caller keeps across a call.
    push rax
    mov rax, qword ptr [rip + stinter_thread_slot@GOTTPOFF]
    sub qword ptr fs:[rax], 1
    pop rax
    jbe 2f                              // the countdown was 0 or has reached 0: sample
    jmp qword ptr [rip + {original}]    // otherwise: the function as it was
2:
    // Sampled path. On entry rsp is 8 past a 16-byte boundary; one push of rbp, nine
    // more pushes and 264 bytes for the vector registers bring it back to one.
    push rbp
    mov rbp, rsp
    push rax
    push rcx
    push rdx
    push rsi
    push rdi
    push r8
    push r9
    push r10
    push r11
    sub rsp, 264
    movups xmmword ptr [rsp], xmm0
    movups xmmword ptr [rsp + 16], xmm1
    movups xmmword ptr [rsp + 32], xmm2
    movups xmmword ptr [rsp + 48], xmm3
    movups xmmword ptr [rsp + 64], xmm4
    movups xmmword ptr [rsp + 80], xmm5
    movups xmmword ptr [rsp + 96], xmm6
    movups xmmword ptr [rsp + 112], xmm7
    movups xmmword ptr [rsp + 128], xmm8
    movups xmmword ptr [rsp + 144], xmm9
    movups xmmword ptr [rsp + 160], xmm10
    movups xmmword ptr [rsp + 176], xmm11
    movups xmmword ptr [rsp + 192], xmm12
    movups xmmword ptr [rsp + 208], xmm13
    movups xmmword ptr [rsp + 224], xmm14
    movups xmmword ptr [rsp + 240], xmm15
    // rdi still holds the object. The second argument is the return address of the
    // hooked function's caller.
    mov rsi, qword ptr [rbp + 8]
    call {sample}
    movups xmm0, xmmword ptr [rsp]
    movups xmm1, xmmword ptr [rsp + 16]
    movups xmm2, xmmword ptr [rsp + 32]
    movups xmm3, xmmword ptr [rsp + 48]
    movups xmm4, xmmword ptr [rsp + 64]
    movups xmm5, xmmword ptr [rsp + 80]
    movups xmm6, xmmword ptr [rsp + 96]
    movups xmm7, xmmword ptr [rsp + 112]
    movups xmm8, xmmword ptr [rsp + 128]
    movups xmm9, xmmword ptr [rsp + 144]
    movups xmm10, xmmword ptr [rsp + 160]
    movups xmm11, xmmword ptr [rsp + 176]
    movups xmm12, xmmword ptr [rsp + 192]
    movups xmm13, xmmword ptr [rsp + 208]
    movups xmm14, xmmword ptr [rsp + 224]
    movups xmm15, xmmword ptr [rsp + 240]
    add rsp, 264
    pop r11
    pop r10
    pop r9
    pop r8
    pop rdi
    pop rsi
    pop rdx
    pop rcx
    add rsp, 8                          // skip the saved rax: rax carries the result
    pop rbp
    // `sample` already ran the original function and handed back what it returned,
    // so go straight back to the caller.
    ret
    .size stinter_hook, . - stinter_hook

    .p2align 4
    .globl stinter_thread_slot_address
    .hidden stinter_thread_slot_address
    .type stinter_thread_slot_address,@function
stinter_thread_slot_address:
    mov rax, qword ptr [rip + stinter_thread_slot@GOTTPOFF]
    add rax, qword ptr fs:[0]
    ret
    .size stinter_thread_slot_address, . - stinter_thread_slot_address
    .popsection
    "#,
    original = sym ORIGINAL,
    sample = sym sample,
);

unsafe extern "C" {
    /// The hook's entry point. Only ever jumped to from the patched function, never
    /// called from Rust.
    fn stinter_hook();

    /// The address of the calling thread's [`ThreadSlot`], as an untyped pointer.
    safe fn stinter_thread_slot_address() -> *mut u8;
}

/// One step of xorshift64*, seeded on first use from the thread id and the clock.
fn next_random(slot: &mut ThreadSlot) -> u64 {
    if slot.random == 0 {
        // SAFETY: reading the time stamp counter has no preconditions.
        slot.random = (unsafe { _rdtsc() } ^ (u64::from(slot.tid) << 32)) | 1;
    }
    slot.random ^= slot.random >> 12;
    slot.random ^= slot.random << 25;
    slot.random ^= slot.random >> 27;
    slot.random.wrapping_mul(0x2545_f491_4f6c_dd1d)
}

/// Reads the current Python frame's code object and instruction pointer, or zeroes
/// when this thread has no Python frame.
fn current_frame(state: &State) -> (u64, u64) {
    let thread = (state.thread_state)();
    if thread.is_null() {
        return (0, 0);
    }
    // SAFETY: a non-null thread state is this thread's own, alive for as long as the
    // thread runs interpreter code, and `current_frame` is a pointer-sized field inside
    // it at the offset the interpreter itself published.
    let frame = unsafe {
        thread
            .add(state.layout.current_frame)
            .cast::<*const u8>()
            .read()
    };
    if frame.is_null() {
        return (0, 0);
    }
    // SAFETY: a non-null current frame belongs to this thread's own frame stack, which
    // only this thread pushes and pops; both fields are words inside it at published
    // offsets. The values are recorded as numbers and never followed.
    unsafe {
        let executable = frame.add(state.layout.executable).cast::<u64>().read();
        let instr = frame.add(state.layout.instr_ptr).cast::<u64>().read();
        // The code object is held as a tagged reference: the low bits are flags.
        (executable & !0b111, instr)
    }
}

/// The sampled path: record one call to the hooked function, and make that call.
///
/// Reached only from the assembly above, with every register saved. `object` is the
/// function's argument and `caller` is the return address of whoever called it.
///
/// Returns whatever the original function left in `rax`, which the assembly passes on
/// to the caller. `_Py_DecRefShared` returns nothing, so there it is noise nobody reads.
extern "C" fn sample(object: *mut u8, caller: usize) -> u64 {
    // SAFETY: the address is this thread's own slot in static thread-local storage,
    // 64 zero-initialised bytes that only this thread and this function ever touch.
    let slot = unsafe { &mut *stinter_thread_slot_address().cast::<ThreadSlot>() };
    // SAFETY: the patch that leads here is written only after ORIGINAL is set to the
    // address of the function's displaced entry, which takes the same one argument.
    let original: extern "C" fn(*mut u8) -> u64 =
        unsafe { std::mem::transmute(ORIGINAL.load(Ordering::Relaxed)) };

    let state = match STATE.get() {
        Some(state) if ACTIVE.load(Ordering::Relaxed) && slot.busy == 0 => state,
        // Off, or already inside a sample on this thread: only run the function.
        _ => {
            slot.countdown = if slot.busy == 0 { NEVER } else { WHILE_BUSY };
            return original(object);
        }
    };
    slot.busy = 1;

    if slot.tid == 0 {
        // SAFETY: gettid takes no arguments and cannot fail.
        slot.tid = unsafe { libc::syscall(libc::SYS_gettid) } as u32;
    }
    if slot.ring.is_null() {
        slot.ring = state
            .pool
            .claim(slot.tid)
            .map_or(std::ptr::null(), std::ptr::from_ref);
    }

    // SAFETY: reading the time stamp counter has no preconditions.
    let entered = unsafe { _rdtsc() };
    // SAFETY: the caller is about to drop a reference to `object`, so it is alive now,
    // before the real function runs; its type pointer is a word at a fixed offset in
    // the header. The value is recorded as a number and never followed.
    let ty = unsafe { object.add(OB_TYPE as usize).cast::<u64>().read() };
    let (code, instr) = current_frame(state);

    // SAFETY: as above, reading the time stamp counter has no preconditions.
    let before = unsafe { _rdtsc() };
    let result = original(object);
    // SAFETY: as above.
    let after = unsafe { _rdtsc() };

    // SAFETY: a non-null ring pointer came from this state's pool, which lives for the
    // rest of the process, and this thread claimed it, so it is the ring's one producer.
    match unsafe { slot.ring.as_ref() } {
        Some(ring) => {
            let record = Sample {
                obj: object as u64,
                ty,
                code,
                instr,
                caller: caller as u64,
                tsc: entered,
                cycles: u32::try_from(after.wrapping_sub(before)).unwrap_or(u32::MAX),
                tid: slot.tid,
            };
            // SAFETY: this thread owns the ring (see above) and is not inside another
            // `push`: nested samples return early while `busy` is set.
            unsafe { ring.push(record) };
        }
        None => {
            WITHOUT_RING.fetch_add(1, Ordering::Relaxed);
        }
    }

    let draw = next_random(slot) as usize & (COUNTDOWNS - 1);
    slot.countdown = u64::from(state.countdowns[draw]);
    slot.busy = 0;
    result
}

/// Countdown lengths for sampling 1 call in `rate` on average.
///
/// The lengths follow a geometric distribution, cut into [`COUNTDOWNS`] equal slices of
/// probability, so drawing one at random never falls into step with a loop
/// (DESIGN.md §4.2). The table is built here, at start, because the logarithm it needs
/// has no place on a profiled thread.
#[must_use]
pub fn countdowns(rate: u32) -> Box<[u32; COUNTDOWNS]> {
    let mut table = Box::new([1; COUNTDOWNS]);
    if rate > 1 {
        let keep_going = (1.0 - 1.0 / f64::from(rate)).ln();
        for (slice, length) in table.iter_mut().enumerate() {
            let quantile = (slice as f64 + 0.5) / COUNTDOWNS as f64;
            *length = ((1.0 - quantile).ln() / keep_going).ceil().max(1.0) as u32;
        }
    }
    table
}

/// Gives the hook what the sampled path needs and where the original function is.
///
/// This can be done once per process. Call it after the patch is prepared and before
/// it is committed, so the first hooked call already finds both.
///
/// # Errors
///
/// Hands the state back if the hook was already armed.
pub fn arm(state: State, original: usize) -> Result<(), Box<State>> {
    STATE.set(state).map_err(Box::new)?;
    ORIGINAL.store(original, Ordering::SeqCst);
    Ok(())
}

/// What the hook was armed with, or `None` before [`arm`].
#[must_use]
pub fn state() -> Option<&'static State> {
    STATE.get()
}

/// The address the patched function must jump to.
#[must_use]
pub fn address() -> usize {
    stinter_hook as *const () as usize
}

/// Turns the recording of sampled calls on or off. Off, the hook costs a thread one
/// more sampled-path visit and then only the fast path.
pub fn set_active(active: bool) {
    ACTIVE.store(active, Ordering::SeqCst);
}

/// Whether sampled calls are being recorded.
#[must_use]
pub fn is_active() -> bool {
    ACTIVE.load(Ordering::SeqCst)
}

/// Sampled calls that weren't recorded because every ring was taken.
#[must_use]
pub fn dropped_without_ring() -> u64 {
    WITHOUT_RING.load(Ordering::Relaxed)
}

#[cfg(test)]
mod tests {
    use std::ptr;
    use std::thread;

    use super::*;
    use crate::collector::Tables;
    use crate::patch::install::Prepared;

    #[test]
    fn countdowns_average_the_rate() {
        for rate in [2, 64, 1000] {
            let table = countdowns(rate);
            let mean =
                table.iter().map(|&length| f64::from(length)).sum::<f64>() / COUNTDOWNS as f64;
            let off = (mean / f64::from(rate) - 1.0).abs();
            assert!(off < 0.03, "rate {rate}: mean {mean}");
            assert!(table.iter().all(|&length| length >= 1));
            // Spread out, not a fixed stride.
            assert!(table[COUNTDOWNS - 1] > 4 * table[COUNTDOWNS / 2]);
        }
        assert!(countdowns(1).iter().all(|&length| length == 1));
        assert!(countdowns(0).iter().all(|&length| length == 1));
    }

    /// The stand-in for `PyThreadState_GetUnchecked`: no Python here.
    extern "C" fn no_thread_state() -> *mut u8 {
        ptr::null_mut()
    }

    /// Builds, in its own executable page, a function with CPython 3.15.2's
    /// `_Py_DecRefShared` entry that returns what those instructions computed.
    fn build_function() -> (usize, usize) {
        // mov rax, [rdi+0x10] ; lea rcx, [rax-4] ; lea rax, [rax+rcx*2] ; ret
        const CODE: [u8; 13] = [
            0x48, 0x8b, 0x47, 0x10, 0x48, 0x8d, 0x48, 0xfc, 0x48, 0x8d, 0x04, 0x48, 0xc3,
        ];
        // SAFETY: a fresh anonymous mapping, checked, written within its bounds, then
        // made executable. It is never unmapped: the test process ends first.
        unsafe {
            let memory = libc::mmap(
                ptr::null_mut(),
                4096,
                libc::PROT_READ | libc::PROT_WRITE,
                libc::MAP_PRIVATE | libc::MAP_ANONYMOUS,
                -1,
                0,
            );
            assert_ne!(memory, libc::MAP_FAILED);
            ptr::copy_nonoverlapping(CODE.as_ptr(), memory.cast(), CODE.len());
            assert_eq!(
                libc::mprotect(memory, 4096, libc::PROT_READ | libc::PROT_EXEC),
                0
            );
            (memory as usize, CODE.len())
        }
    }

    /// The whole hook, end to end, on a stand-in function: the one test that arms it,
    /// because a process has one hook.
    #[test]
    fn the_hook_samples_about_one_call_in_n_and_changes_nothing() {
        const RATE: u32 = 64;
        const THREADS: u64 = 4;
        const CALLS: u64 = 400_000;

        let (function, len) = build_function();
        // SAFETY: `function` is the function just assembled, of one pointer argument.
        let call: extern "C" fn(*const u64) -> u64 = unsafe { std::mem::transmute(function) };
        let expected = |shared: u64| shared.wrapping_add(shared.wrapping_sub(4).wrapping_mul(2));

        // SAFETY: `function` is a complete function of `len` bytes.
        let prepared = unsafe { Prepared::new(function, len, address()) }.unwrap();
        let state = State {
            layout: Layout {
                current_frame: 72,
                executable: 0,
                instr_ptr: 56,
            },
            thread_state: no_thread_state,
            pool: Pool::new(8, 1 << 16).unwrap(),
            countdowns: countdowns(RATE),
        };
        arm(state, prepared.original()).unwrap();
        let state = super::state().unwrap();
        // SAFETY: nothing calls the function yet, and it sits in its own page.
        let _patch = unsafe { prepared.commit() }.unwrap();

        // Off: calls go through the hook and nothing is recorded.
        let object = [0xaaaa, 0xbbbb, 40, 0x7e57];
        for _ in 0..1000 {
            assert_eq!(call(object.as_ptr()), expected(40));
        }
        assert!(state.pool.rings().iter().all(|ring| ring.owner() == 0));

        set_active(true);
        // One object every thread shares, and one of its own for each thread.
        let shared = [0xaaaa, 0xbbbb, 40, 0x7e57];
        thread::scope(|scope| {
            for thread in 0..THREADS {
                let shared = &shared;
                scope.spawn(move || {
                    let own = [0xaaaa, 0xbbbb, 100 + thread, 0x7e57];
                    for _ in 0..CALLS / 2 {
                        assert_eq!(call(shared.as_ptr()), expected(40));
                        assert_eq!(call(own.as_ptr()), expected(100 + thread));
                    }
                });
            }
        });
        set_active(false);

        let mut tables = Tables::default();
        tables.begin_window();
        for ring in state.pool.rings() {
            // SAFETY: the worker threads have finished; this is the only consumer.
            unsafe { ring.drain(|record| tables.add(record)) };
        }
        assert_eq!(state.pool.dropped(), 0);
        assert_eq!(dropped_without_ring(), 0);

        // About 1 call in 64 was sampled: 4 threads x 400,000 calls / 64 = 25,000.
        let expected_samples = (THREADS * CALLS / u64::from(RATE)) as f64;
        let ratio = tables.samples as f64 / expected_samples;
        assert!(
            (0.9..1.1).contains(&ratio),
            "{} samples, expected about {expected_samples}",
            tables.samples
        );

        // The shared object was seen by every thread, with the type word it carries.
        let stats = tables.object(shared.as_ptr() as u64).unwrap();
        assert_eq!(stats.threads.len(), THREADS as usize);
        assert_eq!(stats.ty, 0x7e57);
        let half = expected_samples / 2.0;
        assert!(
            (0.8..1.2).contains(&(stats.samples as f64 / half)),
            "{}",
            stats.samples
        );
        // Every record names the caller (this test's code) and no Python frame.
        assert!(
            stats
                .sites
                .keys()
                .all(|site| site.code == 0 && site.caller != 0)
        );
        // Each thread's own object was seen by that thread alone.
        let alone = tables
            .ranked()
            .iter()
            .filter(|(_, stats)| stats.threads.len() == 1)
            .count();
        assert_eq!(alone, THREADS as usize);
    }
}
