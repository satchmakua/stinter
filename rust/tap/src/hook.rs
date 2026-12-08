//! The hook: what every call to the patched `_Py_DecRefShared` runs first.
//!
//! The fast path is assembly: take one from this thread's countdown and, unless it hit
//! zero, jump to the original function. It uses no register it doesn't put back, makes
//! no call, and touches one thread-local word (DESIGN.md §4.2).
//!
//! About 1 call in N reaches `sample`, which records the call and runs the original
//! itself, so it can time it. The sampled path saves and restores every register a
//! caller could be keeping a value in (all but the one that carries the function's
//! result back: `rax`, or `x0`), the vector registers included (`xmm0` to `xmm15`, or
//! `q0` to `q31`): the hooked function is compiled code that never clobbered most of
//! them, and callers inside the interpreter may have been compiled knowing that.
//!
//! On aarch64 a function built with return-address signing may have run its `paciasp`
//! before it reaches the hook. The sampled path hands `sample` the caller's address
//! without the signature, and returns through an address it has taken the signature
//! off (`xpaclri`): the function's own check of it is the one thing the sampled call
//! skips, on the 1 call in N that takes this path.
//!
//! Nothing on either path allocates, takes a lock, or runs Python. The thread-local
//! words live in a block declared here in assembly with the *initial-exec* model, so
//! reaching them is one load and never a call into the dynamic linker (which may
//! allocate the first time a thread touches a library's thread-local storage).

use std::arch::global_asm;
use std::sync::OnceLock;
use std::sync::atomic::{AtomicBool, AtomicIsize, AtomicU64, AtomicUsize, Ordering};

use crate::clock::ticks;
use crate::hot::HotList;
use crate::offsets::{Layout, OB_REF_SHARED, OB_TYPE, ONE_SHARED_REFERENCE, SHARED_FLAGS};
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

/// How many frames up from the current one the sampled path looks for Python code.
/// The current frame is sometimes the interpreter's own entry frame, which runs none.
const FRAME_DEPTH: usize = 4;

/// What [`Sample::instr`] holds when the instruction's offset couldn't be worked out.
pub const NO_OFFSET: u64 = u64::MAX;

/// The largest bytecode offset the sampled path believes. No code object comes close.
const MAX_OFFSET: u64 = 1 << 28;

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
    /// The address of `PyCode_Type`: what a code object's type pointer holds.
    pub code_type: u64,
    /// The addresses waiting to be pinned (DESIGN.md §4.4).
    pub hot: HotList,
    /// The rings threads write their samples to.
    pub pool: Pool,
    /// Countdown lengths to draw from, spread so their average is the sampling rate.
    pub countdowns: Box<[u32; COUNTDOWNS]>,
}

static STATE: OnceLock<State> = OnceLock::new();

/// The address that goes on with the hooked function from where the patch left it.
/// The fast path jumps through it.
static ORIGINAL: AtomicUsize = AtomicUsize::new(0);

/// The address that runs the hooked function as it was, from the top: what [`sample`]
/// calls. It differs from [`ORIGINAL`] only where the patch sits past an instruction
/// that a fresh call has to run again (aarch64's `paciasp`).
static CALL: AtomicUsize = AtomicUsize::new(0);

/// Whether sampled calls are recorded. Off before start, after stop, and in a forked
/// child.
static ACTIVE: AtomicBool = AtomicBool::new(false);

/// Sampled calls not recorded because every ring was already taken by another thread.
static WITHOUT_RING: AtomicU64 = AtomicU64::new(0);

/// Whether a listed object is pinned whatever its shared count field holds. Off, only
/// an object with a flag set there is pinned, which can't change how the interpreter
/// reads it (DESIGN.md §4.4).
static PIN_ANY: AtomicBool = AtomicBool::new(false);

#[cfg(target_arch = "x86_64")]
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

// The thread slot is aligned to 16 bytes here, not to a cache line as on x86-64. The
// hook reaches it at a fixed offset from the thread pointer, so the dynamic loader has to
// fit this library's thread-local block into the space it set aside at startup, and
// glibc on aarch64 refuses a block aligned beyond its own thread control block's
// alignment: with 64, loading the tap fails with "cannot allocate memory in static TLS
// block". 16 is the alignment the aarch64 thread-local ABI itself uses. The fast path
// touches only the first word, which no alignment of 8 or more can split across lines.
#[cfg(target_arch = "aarch64")]
global_asm!(
    r#"
    .pushsection .tbss.stinter_thread_slot,"awT",%nobits
    .p2align 4
    .type stinter_thread_slot,%object
    .size stinter_thread_slot,64
stinter_thread_slot:
    .zero 64
    .popsection

    .pushsection .text.stinter_hook,"ax",%progbits
    .p2align 4
    .globl stinter_hook
    .hidden stinter_hook
    .type stinter_hook,%function
stinter_hook:
    // Fast path. x16 and x17 are the two registers code between a call and its
    // function may use, and no caller keeps the flags across a call.
    hint #34                            // bti c: a landing pad, where one is needed
    mrs x16, tpidr_el0
    adrp x17, :gottprel:stinter_thread_slot
    ldr x17, [x17, :gottprel_lo12:stinter_thread_slot]
    add x16, x16, x17
    ldr x17, [x16]
    subs x17, x17, #1
    str x17, [x16]
    b.ls 2f                             // the countdown was 0 or has reached 0: sample
    adrp x16, {original}
    ldr x16, [x16, :lo12:{original}]
    br x16                              // otherwise: the function as it was
2:
    // Sampled path. 16 bytes for the frame, 144 for x0 to x15 and x18, and 512 for
    // the vector registers keep sp on a 16-byte boundary.
    stp x29, x30, [sp, #-16]!
    mov x29, sp
    sub sp, sp, #656
    stp x0, x1, [sp]
    stp x2, x3, [sp, #16]
    stp x4, x5, [sp, #32]
    stp x6, x7, [sp, #48]
    stp x8, x9, [sp, #64]
    stp x10, x11, [sp, #80]
    stp x12, x13, [sp, #96]
    stp x14, x15, [sp, #112]
    str x18, [sp, #128]
    stp q0, q1, [sp, #144]
    stp q2, q3, [sp, #176]
    stp q4, q5, [sp, #208]
    stp q6, q7, [sp, #240]
    stp q8, q9, [sp, #272]
    stp q10, q11, [sp, #304]
    stp q12, q13, [sp, #336]
    stp q14, q15, [sp, #368]
    stp q16, q17, [sp, #400]
    stp q18, q19, [sp, #432]
    stp q20, q21, [sp, #464]
    stp q22, q23, [sp, #496]
    stp q24, q25, [sp, #528]
    stp q26, q27, [sp, #560]
    stp q28, q29, [sp, #592]
    stp q30, q31, [sp, #624]
    // x0 still holds the object. The second argument is the return address of the
    // hooked function's caller: x30, without the signature a `paciasp` left in place
    // at the function's entry has put on it. The signed one is already saved.
    hint #7                             // xpaclri: a no-op where nothing is signed
    mov x1, x30
    bl {sample}
    ldp q0, q1, [sp, #144]
    ldp q2, q3, [sp, #176]
    ldp q4, q5, [sp, #208]
    ldp q6, q7, [sp, #240]
    ldp q8, q9, [sp, #272]
    ldp q10, q11, [sp, #304]
    ldp q12, q13, [sp, #336]
    ldp q14, q15, [sp, #368]
    ldp q16, q17, [sp, #400]
    ldp q18, q19, [sp, #432]
    ldp q20, q21, [sp, #464]
    ldp q22, q23, [sp, #496]
    ldp q24, q25, [sp, #528]
    ldp q26, q27, [sp, #560]
    ldp q28, q29, [sp, #592]
    ldp q30, q31, [sp, #624]
    ldr x1, [sp, #8]                    // not x0: it carries the result
    ldp x2, x3, [sp, #16]
    ldp x4, x5, [sp, #32]
    ldp x6, x7, [sp, #48]
    ldp x8, x9, [sp, #64]
    ldp x10, x11, [sp, #80]
    ldp x12, x13, [sp, #96]
    ldp x14, x15, [sp, #112]
    ldr x18, [sp, #128]
    add sp, sp, #656
    ldp x29, x30, [sp], #16
    // `sample` already ran the original function and handed back what it returned,
    // so go straight back to the caller, whose address may still carry a signature.
    hint #7                             // xpaclri
    ret
    .size stinter_hook, . - stinter_hook

    .p2align 4
    .globl stinter_thread_slot_address
    .hidden stinter_thread_slot_address
    .type stinter_thread_slot_address,%function
stinter_thread_slot_address:
    mrs x0, tpidr_el0
    adrp x1, :gottprel:stinter_thread_slot
    ldr x1, [x1, :gottprel_lo12:stinter_thread_slot]
    add x0, x0, x1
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
        slot.random = (ticks() ^ (u64::from(slot.tid) << 32)) | 1;
    }
    slot.random ^= slot.random >> 12;
    slot.random ^= slot.random << 25;
    slot.random ^= slot.random >> 27;
    slot.random.wrapping_mul(0x2545_f491_4f6c_dd1d)
}

/// Finds the Python code this thread is running: the code object's address and the
/// offset of the current instruction in its bytecode, in bytes.
///
/// Returns zeroes when the thread runs no Python code. The offset is [`NO_OFFSET`] when
/// the code object is known but its bytecode isn't where expected.
///
/// The offset is taken here, not at report time, because each thread runs its own copy
/// of a code object's bytecode: the frame's instruction pointer means nothing without
/// the address of that thread's copy, which can be gone by the time the program ends.
fn current_frame(state: &State) -> (u64, u64) {
    let layout = &state.layout;
    let thread = (state.thread_state)();
    if thread.is_null() {
        return (0, 0);
    }
    // SAFETY: a non-null thread state is this thread's own, alive for as long as the
    // thread runs interpreter code, and `current_frame` is a pointer-sized field inside
    // it at the offset the interpreter itself published.
    let mut frame = unsafe { thread.add(layout.current_frame).cast::<*const u8>().read() };
    for _ in 0..FRAME_DEPTH {
        if frame.is_null() {
            break;
        }
        // SAFETY: a non-null frame reached from the thread state belongs to this
        // thread's own frame stack, which only this thread pushes and pops, and the
        // field is a word inside it at a published offset.
        let executable = unsafe { frame.add(layout.executable).cast::<u64>().read() };
        // The frame holds what it runs as a tagged reference: the low bits are flags.
        let code = (executable & !0b111) as *const u8;
        // SAFETY: a running frame owns a reference to what it executes, so a non-null
        // `code` is a live object for as long as this thread is in the frame, and its
        // type pointer is a word in the header. `previous` is a word in the frame.
        let (ty, previous) = unsafe {
            (
                if code.is_null() {
                    0
                } else {
                    code.add(OB_TYPE as usize).cast::<u64>().read()
                },
                frame.add(layout.previous).cast::<*const u8>().read(),
            )
        };
        if ty != state.code_type || ty == 0 {
            // An entry frame, or something else that isn't Python code: look further up.
            frame = previous;
            continue;
        }
        // SAFETY: `code` is a live code object (checked by its type just above), so
        // `co_tlbc` is a pointer inside it at the published offset. The array it points
        // to starts with its length, then one bytecode address per thread index;
        // CPython frees a replaced array only after every running thread has moved on
        // from it. The frame's `tlbc_index` and `instr_ptr` are fields of this
        // thread's own frame.
        let offset = unsafe {
            let copies = code.add(layout.co_tlbc).cast::<*const u8>().read();
            let index = frame.add(layout.tlbc_index).cast::<i32>().read();
            let instr = frame.add(layout.instr_ptr).cast::<u64>().read();
            if copies.is_null() || index < 0 || index as isize >= copies.cast::<isize>().read() {
                NO_OFFSET
            } else {
                let base = copies.add(8 + 8 * index as usize).cast::<u64>().read();
                let offset = instr.wrapping_sub(base);
                if base != 0 && offset < MAX_OFFSET {
                    offset
                } else {
                    NO_OFFSET
                }
            }
        };
        return (code as u64, offset);
    }
    (0, 0)
}

/// The sampled path: record one call to the hooked function, and make that call.
///
/// Reached only from the assembly above, with every register saved. `object` is the
/// function's argument and `caller` is the return address of whoever called it.
///
/// Returns whatever the original function left in its result register, which the
/// assembly passes on to the caller. `_Py_DecRefShared` returns nothing, so there it is noise nobody reads.
extern "C" fn sample(object: *mut u8, caller: usize) -> u64 {
    // SAFETY: the address is this thread's own slot in static thread-local storage,
    // 64 zero-initialised bytes that only this thread and this function ever touch.
    let slot = unsafe { &mut *stinter_thread_slot_address().cast::<ThreadSlot>() };
    // SAFETY: the patch that leads here is written only after CALL is set to the
    // address of the function's displaced entry, which takes the same one argument.
    let original: extern "C" fn(*mut u8) -> u64 =
        unsafe { std::mem::transmute(CALL.load(Ordering::Relaxed)) };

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

    let entered = ticks();
    // SAFETY: the caller is about to drop a reference to `object`, so it is alive now,
    // before the real function runs; its type pointer is a word at a fixed offset in
    // the header. The value is recorded as a number and never followed.
    let ty = unsafe { object.add(OB_TYPE as usize).cast::<u64>().read() };
    let (code, instr) = current_frame(state);
    if !state.hot.is_empty() {
        // SAFETY: the caller still holds the reference it is about to drop, so the
        // object is alive, and `ob_ref_shared` is an atomic word at a fixed offset in
        // its header that any thread may read and add to.
        let shared = unsafe { &*object.add(OB_REF_SHARED).cast::<AtomicIsize>() };
        // A reference in a field with no flag set would keep it off zero, and the
        // interpreter reads such an object differently (see `SHARED_FLAGS`). So unless
        // told to pin whatever it finds, the tap pins only where a flag is set: flags
        // never clear, so the check can't go stale before the add.
        let harmless =
            PIN_ANY.load(Ordering::Relaxed) || shared.load(Ordering::Relaxed) & SHARED_FLAGS != 0;
        if harmless && state.hot.claim(object as usize) {
            // The collector asked for this object to be kept alive, and this thread
            // won the right to do it. Take one reference, the way `Py_INCREF` does for
            // a thread that doesn't own the object: one atomic add to the shared count.
            shared.fetch_add(ONE_SHARED_REFERENCE, Ordering::SeqCst);
        }
    }

    let before = ticks();
    let result = original(object);
    let after = ticks();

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
/// `resume` is where a call that has reached the patch goes on
/// ([`Prepared::original`](crate::patch::install::Prepared::original)), and `call` is
/// where a fresh call of the function starts
/// ([`Prepared::call`](crate::patch::install::Prepared::call)).
///
/// This can be done once per process. Call it after the patch is prepared and before
/// it is committed, so the first hooked call already finds everything.
///
/// # Errors
///
/// Hands the state back if the hook was already armed.
pub fn arm(state: State, resume: usize, call: usize) -> Result<(), Box<State>> {
    STATE.set(state).map_err(Box::new)?;
    CALL.store(call, Ordering::SeqCst);
    ORIGINAL.store(resume, Ordering::SeqCst);
    Ok(())
}

/// The hooked function as it was before the patch, or `None` before [`arm`].
#[must_use]
pub fn original() -> Option<extern "C" fn(*mut u8) -> u64> {
    let address = CALL.load(Ordering::SeqCst);
    // SAFETY: a non-zero address was stored by `arm`: the function's displaced entry,
    // which takes the same one argument the function does.
    (address != 0)
        .then(|| unsafe { std::mem::transmute::<usize, extern "C" fn(*mut u8) -> u64>(address) })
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

/// Chooses which listed objects the sampled path pins: any of them, or only those a
/// pin can't change the behaviour of (an object with a flag set in its shared count
/// field; see [`SHARED_FLAGS`]).
pub fn set_pin_any(any: bool) {
    PIN_ANY.store(any, Ordering::SeqCst);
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
    #[cfg(target_arch = "x86_64")]
    fn build_function() -> (usize, usize) {
        // mov rax, [rdi+0x10] ; lea rcx, [rax-4] ; lea rax, [rax+rcx*2] ; ret
        build(&[
            0x48, 0x8b, 0x47, 0x10, 0x48, 0x8d, 0x48, 0xfc, 0x48, 0x8d, 0x04, 0x48, 0xc3,
        ])
    }

    /// Builds, in its own executable page, a function that computes what the x86-64
    /// stand-in does, built the way a distribution builds CPython: it signs its return
    /// address on the way in and checks it on the way out.
    #[cfg(target_arch = "aarch64")]
    fn build_function() -> (usize, usize) {
        // paciasp ; stp x29, x30, [sp, #-16]! ; ldr x8, [x0, #16] ; sub x9, x8, #4 ;
        // add x0, x8, x9, lsl #1 ; ldp x29, x30, [sp], #16 ; autiasp ; ret
        let words: [u32; 8] = [
            0xd503_233f,
            0xa9bf_7bfd,
            0xf940_0808,
            0xd100_1109,
            0x8b09_0500,
            0xa8c1_7bfd,
            0xd503_23bf,
            0xd65f_03c0,
        ];
        build(&words.map(u32::to_le_bytes).concat())
    }

    fn build(code: &[u8]) -> (usize, usize) {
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
            ptr::copy_nonoverlapping(code.as_ptr(), memory.cast(), code.len());
            assert_eq!(
                libc::mprotect(memory, 4096, libc::PROT_READ | libc::PROT_EXEC),
                0
            );
            (memory as usize, code.len())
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
                previous: 8,
                executable: 0,
                instr_ptr: 56,
                tlbc_index: 72,
                co_tlbc: 224,
            },
            thread_state: no_thread_state,
            code_type: 0,
            hot: HotList::new(),
            pool: Pool::new(8, 1 << 16).unwrap(),
            countdowns: countdowns(RATE),
        };
        arm(state, prepared.original(), prepared.call()).unwrap();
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

        // An address on the hot list is pinned by the next sampled call on it: one
        // reference added to the word at offset 16, once. That holds for an object
        // with a flag set in that word (41 is ten references and one flag). An object
        // with none (40) is left alone, because a reference there would change how
        // the interpreter reads it.
        let flagged: [AtomicU64; 4] = [0xaaaa, 0xbbbb, 41, 0x7e57].map(AtomicU64::new);
        let plain: [AtomicU64; 4] = [0xaaaa, 0xbbbb, 40, 0x7e57].map(AtomicU64::new);
        let flagged_address = flagged.as_ptr() as usize;
        let plain_address = plain.as_ptr() as usize;
        assert!(state.hot.insert(flagged_address));
        assert!(state.hot.insert(plain_address));
        let hammer = || {
            set_active(true);
            // A new thread each time: the last was told to stop counting when the hook
            // went off.
            thread::scope(|scope| {
                scope.spawn(|| {
                    for _ in 0..25_000 {
                        // A pin lands before the function runs, so the function sees it.
                        for object in [&flagged, &plain] {
                            let result = call(object.as_ptr().cast());
                            assert_eq!(result, expected(object[2].load(Ordering::Relaxed)));
                        }
                    }
                });
            });
            set_active(false);
        };
        hammer();
        assert_eq!(flagged[2].load(Ordering::Relaxed), 45);
        assert_eq!(plain[2].load(Ordering::Relaxed), 40);
        assert_eq!(state.hot.take_pinned(), [flagged_address]);

        // Told to pin whatever it finds, it pins the plain one too.
        set_pin_any(true);
        hammer();
        set_pin_any(false);
        assert_eq!(flagged[2].load(Ordering::Relaxed), 45);
        assert_eq!(plain[2].load(Ordering::Relaxed), 44);
        assert_eq!(state.hot.take_pinned(), [plain_address]);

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
        // Each thread's own object was seen by that thread alone. The two listed ones
        // were each seen by the two threads that hammered them.
        let alone = tables
            .ranked()
            .iter()
            .filter(|(_, stats)| stats.threads.len() == 1)
            .count();
        assert_eq!(alone, THREADS as usize);
        for listed in [flagged_address, plain_address] {
            assert!(tables.object(listed as u64).unwrap().threads.len() <= 2);
        }
    }
}
