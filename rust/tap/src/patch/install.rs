//! Writing the patch into the running process, and taking it out again.
//!
//! The function gets a direct jump to a page mapped within reach: 5 bytes at its entry
//! on x86-64; on aarch64 one instruction, the first, or the second when the first is a
//! landing pad. That page holds two things: a *gate*, an indirect jump to the hook
//! (which lives in the tap's own library, usually too far for a direct jump), and the
//! *original*, the displaced instructions followed by a jump back into the function.
//!
//! ```text
//! function:  jmp gate ─────────────► gate:      jmp [hook]
//!            (padding)                original:  <displaced instructions>
//! function+displaced:  ... ◄──────────────────── jmp function+displaced
//! ```
//!
//! No memory is ever writable and executable at once (DESIGN.md §6.7): the nearby page
//! is written, then made read-and-execute; the function's page is made read-and-write
//! for the few instructions it takes to write the jump, then read-and-execute again.

use std::fs;
use std::mem::MaybeUninit;
use std::ptr;

use super::Refusal;
use arch::{ENTRY_BYTES, GATE_LEN, NEARBY};

/// What the patch is on this processor: the gate, what the jump displaces, and the jump.
#[cfg(target_arch = "x86_64")]
mod arch {
    use super::super::Refusal;
    use super::super::x86_64::{JUMP_LEN, check_body, relocate};
    use super::Plan;

    /// The gate: `jmp qword ptr [rip+0]`, two bytes of padding, then the address.
    pub const GATE_LEN: usize = 16;

    /// Bytes of the entry the relocator is shown, and the most the patch replaces: the
    /// longest instruction is 15 bytes, so a 5-byte jump never displaces more than
    /// 4 + 15.
    pub const ENTRY_BYTES: usize = 20;

    /// How far from the function the nearby page may be. Well inside a 32-bit jump's
    /// reach, which leaves room for the displaced instructions' own targets.
    pub const NEARBY: usize = 1 << 30;

    /// The code this processor's patch may be restored to: read and execute.
    pub const fn executable(_address: usize) -> libc::c_int {
        libc::PROT_READ | libc::PROT_EXEC
    }

    pub fn gate(hook: usize) -> [u8; GATE_LEN] {
        let mut gate = [0xcc; GATE_LEN];
        gate[..6].copy_from_slice(&[0xff, 0x25, 0x02, 0x00, 0x00, 0x00]);
        gate[8..].copy_from_slice(&(hook as u64).to_le_bytes());
        gate
    }

    pub fn plan(body: &[u8], target: u64, original: u64) -> Result<Plan, Refusal> {
        let relocated = relocate(&body[..body.len().min(ENTRY_BYTES)], target, original)?;
        check_body(body, target, relocated.displaced)?;
        Ok(Plan {
            code: relocated.code,
            at: 0,
            len: relocated.displaced,
            resume: 0,
        })
    }

    /// `jmp rel32` to the gate, then breakpoints over the rest of the displaced bytes:
    /// nothing may land there, and if something does it stops at once.
    pub fn jump(from: u64, to: u64) -> Result<[u8; ENTRY_BYTES], Refusal> {
        let mut jump = [0xcc; ENTRY_BYTES];
        let distance = to as i64 - (from as i64 + JUMP_LEN as i64);
        let distance = i32::try_from(distance).map_err(|_| Refusal::OutOfReach)?;
        jump[0] = 0xe9;
        jump[1..JUMP_LEN].copy_from_slice(&distance.to_le_bytes());
        Ok(jump)
    }

    /// Nothing to do: this processor sees code the moment it is written.
    pub const fn flush(_start: *const u8, _len: usize) {}
}

/// What the patch is on this processor: the gate, what the jump displaces, and the jump.
#[cfg(target_arch = "aarch64")]
mod arch {
    use std::arch::asm;
    use std::fs;

    use super::super::Refusal;
    use super::super::aarch64::{self, WORD, check_body, relocate};
    use super::Plan;

    pub use super::super::aarch64::GATE_LEN;

    /// Bytes of the entry the relocator is shown: a landing pad and the instruction
    /// after it. The patch itself replaces one instruction.
    pub const ENTRY_BYTES: usize = 2 * WORD;

    /// How far from the function the nearby page may be: a megabyte inside a `b`'s
    /// reach, so the jump there and the jump back both fit.
    pub const NEARBY: usize = (aarch64::REACH as usize) - (1 << 20);

    /// `PROT_BTI`: indirect jumps into the page must land on a landing pad.
    const PROT_BTI: libc::c_int = 0x10;

    /// Whether the mapping that holds `address` is guarded: built with branch target
    /// identification and mapped with it on (`bt` among the mapping's flags).
    fn is_guarded(address: usize) -> bool {
        let Ok(maps) = fs::read_to_string("/proc/self/smaps") else {
            return false;
        };
        let mut inside = false;
        for line in maps.lines() {
            if let Some(flags) = line.strip_prefix("VmFlags:") {
                if inside {
                    return flags.split_whitespace().any(|flag| flag == "bt");
                }
            } else if let Some((start, end)) = line
                .split_whitespace()
                .next()
                .and_then(|range| range.split_once('-'))
                && let (Ok(start), Ok(end)) = (
                    usize::from_str_radix(start, 16),
                    usize::from_str_radix(end, 16),
                )
            {
                inside = (start..end).contains(&address);
            }
        }
        false
    }

    /// The protection the code at `address` is restored to: read and execute, and
    /// guarded if it was.
    pub fn executable(address: usize) -> libc::c_int {
        let guard = if is_guarded(address) { PROT_BTI } else { 0 };
        libc::PROT_READ | libc::PROT_EXEC | guard
    }

    pub fn gate(hook: usize) -> [u8; GATE_LEN] {
        aarch64::gate(hook as u64)
    }

    pub fn plan(body: &[u8], target: u64, original: u64) -> Result<Plan, Refusal> {
        let relocated = relocate(&body[..body.len().min(ENTRY_BYTES)], target, original)?;
        check_body(body, relocated.at)?;
        Ok(Plan {
            code: relocated.code,
            at: relocated.at,
            len: WORD,
            resume: relocated.resume,
        })
    }

    /// `b` to the gate.
    pub fn jump(from: u64, to: u64) -> Result<[u8; ENTRY_BYTES], Refusal> {
        let mut jump = [0; ENTRY_BYTES];
        jump[..WORD].copy_from_slice(&aarch64::jump(from, to)?);
        Ok(jump)
    }

    /// Makes the processor forget what it has cached of the `len` bytes of code at
    /// `start`, so it runs what was just written there.
    pub fn flush(start: *const u8, len: usize) {
        let control: u64;
        // SAFETY: Linux lets every program read the cache type register, and the read
        // touches no memory and no flags.
        unsafe {
            asm!("mrs {}, ctr_el0", out(reg) control, options(nomem, nostack, preserves_flags));
        }
        // The register gives each cache's line length as a power of two, in words.
        let data_line = 4_usize << (control >> 16 & 0xf);
        let code_line = 4_usize << (control & 0xf);
        let (start, end) = (start as usize, start as usize + len);
        // SAFETY: the caller's bytes are mapped and readable, which is all these cache
        // instructions ask of an address; they change no memory the program can see.
        unsafe {
            for line in (start & !(data_line - 1)..end).step_by(data_line) {
                asm!("dc cvau, {}", in(reg) line, options(nostack, preserves_flags));
            }
            asm!("dsb ish", options(nostack, preserves_flags));
            for line in (start & !(code_line - 1)..end).step_by(code_line) {
                asm!("ic ivau, {}", in(reg) line, options(nostack, preserves_flags));
            }
            asm!("dsb ish", "isb", options(nostack, preserves_flags));
        }
    }
}

/// What a patch comes to, worked out before anything is written.
struct Plan {
    /// The original: the displaced instructions for the nearby page, with their jump
    /// back.
    code: Vec<u8>,
    /// Where in the function the patch starts.
    at: usize,
    /// How many bytes of the function the patch replaces.
    len: usize,
    /// Where in `code` a call that has reached the patch goes on.
    resume: usize,
}

/// A patch that has been worked out and whose nearby page is in place, but whose jump
/// isn't written yet. The function still runs untouched.
#[derive(Debug)]
pub struct Prepared {
    /// The first byte the patch replaces.
    target: *mut u8,
    len: usize,
    resume: usize,
    page: *mut u8,
}

/// A patch that is in place.
#[derive(Debug)]
pub struct Patch {
    target: *mut u8,
    len: usize,
    resume: usize,
    saved: [u8; ENTRY_BYTES],
    page: *mut u8,
}

// SAFETY: the pointers name process-wide code addresses, not thread-owned data; the
// methods that write through them are `unsafe` and state when that is allowed.
unsafe impl Send for Patch {}

fn page_size() -> usize {
    // SAFETY: sysconf with a valid name has no preconditions.
    let size = unsafe { libc::sysconf(libc::_SC_PAGESIZE) };
    usize::try_from(size).unwrap_or(4096)
}

fn errno() -> i32 {
    std::io::Error::last_os_error().raw_os_error().unwrap_or(0)
}

/// Whether `address` is in a mapping that is read-and-execute and not writable.
fn is_plain_code(address: usize) -> bool {
    let Ok(maps) = fs::read_to_string("/proc/self/maps") else {
        return false;
    };
    maps.lines().any(|line| {
        let mut fields = line.split_whitespace();
        let (Some(range), Some(permissions)) = (fields.next(), fields.next()) else {
            return false;
        };
        let Some((start, end)) = range.split_once('-') else {
            return false;
        };
        let (Ok(start), Ok(end)) = (
            usize::from_str_radix(start, 16),
            usize::from_str_radix(end, 16),
        ) else {
            return false;
        };
        (start..end).contains(&address) && permissions.starts_with("r-x")
    })
}

/// Maps one fresh, writable page within [`NEARBY`] of `target`, below it if possible.
fn map_nearby(target: usize) -> Option<*mut u8> {
    let page = page_size();
    let base = target & !(page - 1);
    let step = 16 * page;
    for distance in (step..NEARBY).step_by(step) {
        for wanted in [base.checked_sub(distance), base.checked_add(distance)] {
            let Some(wanted) = wanted.filter(|&address| address >= 0x1_0000) else {
                continue;
            };
            // SAFETY: MAP_FIXED_NOREPLACE never replaces an existing mapping: it fails
            // if the address is taken. The result is checked before use.
            let mapped = unsafe {
                libc::mmap(
                    wanted as *mut libc::c_void,
                    page,
                    libc::PROT_READ | libc::PROT_WRITE,
                    libc::MAP_PRIVATE | libc::MAP_ANONYMOUS | libc::MAP_FIXED_NOREPLACE,
                    -1,
                    0,
                )
            };
            if mapped == libc::MAP_FAILED {
                continue;
            }
            if mapped as usize == wanted {
                return Some(mapped.cast());
            }
            // A kernel older than 4.17 takes the address as a hint. Give it back.
            // SAFETY: `mapped` is the one-page mapping just made.
            unsafe { libc::munmap(mapped, page) };
        }
    }
    None
}

/// Changes the protection of the pages that hold `len` bytes at `address`.
///
/// # Safety
///
/// The caller must own the right to change those pages, and nothing may need them
/// executable while they aren't.
unsafe fn protect(address: *mut u8, len: usize, protection: libc::c_int) -> Result<(), Refusal> {
    let page = page_size();
    let start = address as usize & !(page - 1);
    let end = (address as usize + len).next_multiple_of(page);
    // SAFETY: the range is whole pages around memory the caller vouches for.
    let result = unsafe { libc::mprotect(start as *mut libc::c_void, end - start, protection) };
    if result == 0 {
        Ok(())
    } else {
        Err(Refusal::Protect { errno: errno() })
    }
}

/// Overwrites `bytes.len()` bytes of code at `target`, with this thread's signals held
/// back so no handler runs while the page isn't executable.
///
/// # Safety
///
/// `target` must be code that no other thread can be executing, in a page this thread
/// isn't itself running from.
unsafe fn write_code(target: *mut u8, bytes: &[u8]) -> Result<(), Refusal> {
    let executable = arch::executable(target as usize);
    let mut everything = MaybeUninit::<libc::sigset_t>::uninit();
    let mut before = MaybeUninit::<libc::sigset_t>::uninit();
    // SAFETY: both sets are valid for writes; sigfillset initialises the first and
    // pthread_sigmask the second.
    unsafe {
        libc::sigfillset(everything.as_mut_ptr());
        libc::pthread_sigmask(libc::SIG_SETMASK, everything.as_ptr(), before.as_mut_ptr());
    }
    // SAFETY: the caller vouches for the page; it is made writable, written, and made
    // executable again before anything else on this thread runs.
    let result = unsafe {
        protect(target, bytes.len(), libc::PROT_READ | libc::PROT_WRITE).and_then(|()| {
            ptr::copy_nonoverlapping(bytes.as_ptr(), target, bytes.len());
            protect(target, bytes.len(), executable)
        })
    };
    arch::flush(target, bytes.len());
    // SAFETY: `before` was initialised by the first pthread_sigmask call.
    unsafe { libc::pthread_sigmask(libc::SIG_SETMASK, before.as_ptr(), ptr::null_mut()) };
    result
}

impl Prepared {
    /// Works out the patch for the function at `target` and builds its nearby page.
    /// Nothing in the function changes yet.
    ///
    /// # Errors
    ///
    /// A [`Refusal`] if the function isn't plain code, its entry can't be relocated,
    /// its body jumps back into the patched bytes, no page is free nearby, or the
    /// system won't make that page executable.
    ///
    /// # Safety
    ///
    /// `target` must be the first byte of a function whose body is `body_len` readable
    /// bytes.
    pub unsafe fn new(target: usize, body_len: usize, hook: usize) -> Result<Self, Refusal> {
        if !is_plain_code(target) {
            return Err(Refusal::NotCode);
        }
        // SAFETY: the caller promises `body_len` readable bytes at `target`.
        let body = unsafe { std::slice::from_raw_parts(target as *const u8, body_len) };
        let page = map_nearby(target).ok_or(Refusal::NoRoomNearby)?;
        let build = || {
            let plan = arch::plan(body, target as u64, page as u64 + GATE_LEN as u64)?;
            let gate = arch::gate(hook);
            // SAFETY: the page is a fresh, writable mapping of at least a page, and the
            // gate plus a few dozen bytes of code fit in it many times over.
            unsafe {
                ptr::copy_nonoverlapping(gate.as_ptr(), page, GATE_LEN);
                ptr::copy_nonoverlapping(plan.code.as_ptr(), page.add(GATE_LEN), plan.code.len());
                protect(page, page_size(), libc::PROT_READ | libc::PROT_EXEC)?;
            }
            arch::flush(page, GATE_LEN + plan.code.len());
            Ok(plan)
        };
        match build() {
            Ok(plan) => Ok(Self {
                target: (target + plan.at) as *mut u8,
                len: plan.len,
                resume: plan.resume,
                page,
            }),
            Err(refusal) => {
                // SAFETY: the page is the mapping made above and nothing points into it.
                unsafe { libc::munmap(page.cast(), page_size()) };
                Err(refusal)
            }
        }
    }

    /// The address to jump to from the patch in order to go on with the function as it
    /// was: the displaced instructions, then the rest of the function.
    #[must_use]
    pub fn original(&self) -> usize {
        self.page as usize + GATE_LEN + self.resume
    }

    /// The address to call in order to run the function as it was, from the top. It is
    /// [`original`](Self::original), except where the patch sits past an instruction a
    /// fresh call has to run again (aarch64's `paciasp`).
    #[must_use]
    pub fn call(&self) -> usize {
        self.page as usize + GATE_LEN
    }

    /// Writes the jump. From here on every call to the function reaches the hook.
    ///
    /// # Errors
    ///
    /// [`Refusal::Protect`] if the system won't let the function's page be changed. If
    /// that happens on the way *back* to executable, the page is left unusable and the
    /// process can't go on calling the function.
    ///
    /// # Safety
    ///
    /// No other thread may be running, or able to start running, the function's first
    /// bytes while this writes them; and the calling code must not sit in the same page
    /// as the function.
    pub unsafe fn commit(self) -> Result<Patch, Refusal> {
        let mut saved = [0; ENTRY_BYTES];
        // SAFETY: `len` bytes at the target were readable when `new` decoded them.
        unsafe { ptr::copy_nonoverlapping(self.target, saved.as_mut_ptr(), self.len) };
        let jump = arch::jump(self.target as u64, self.page as u64)?;
        // SAFETY: the caller promises no other thread is in these bytes and that this
        // code isn't in the same page.
        unsafe { write_code(self.target, &jump[..self.len])? };
        Ok(Patch {
            target: self.target,
            len: self.len,
            resume: self.resume,
            saved,
            page: self.page,
        })
    }
}

impl Patch {
    /// The address that goes on with the function as it was. See
    /// [`Prepared::original`].
    #[must_use]
    pub fn original(&self) -> usize {
        self.page as usize + GATE_LEN + self.resume
    }

    /// Puts the function's own bytes back.
    ///
    /// The nearby page stays mapped: a thread may still be inside the displaced
    /// instructions, and a page of memory is cheaper than finding out.
    ///
    /// # Errors
    ///
    /// [`Refusal::Protect`], as for [`Prepared::commit`].
    ///
    /// # Safety
    ///
    /// As for [`Prepared::commit`]: no other thread may be running the function's first
    /// bytes.
    pub unsafe fn remove(self) -> Result<(), Refusal> {
        // SAFETY: the caller promises no other thread is in these bytes.
        unsafe { write_code(self.target, &self.saved[..self.len]) }
    }
}

#[cfg(test)]
mod tests {
    use std::sync::atomic::{AtomicUsize, Ordering};

    use super::*;

    static CALLS: AtomicUsize = AtomicUsize::new(0);
    static ORIGINAL: AtomicUsize = AtomicUsize::new(0);

    /// A stand-in hook: count the call, then run the function as it was.
    extern "C" fn counting_hook(object: *const u64) -> u64 {
        CALLS.fetch_add(1, Ordering::SeqCst);
        // SAFETY: ORIGINAL holds `Prepared::original()`, which runs the patched
        // function's own code with the same signature.
        let original: extern "C" fn(*const u64) -> u64 =
            unsafe { std::mem::transmute(ORIGINAL.load(Ordering::SeqCst)) };
        original(object)
    }

    /// A function that starts with CPython 3.15.2's `_Py_DecRefShared` entry and then
    /// returns what those instructions computed:
    /// mov rax, [rdi+0x10] ; lea rcx, [rax-4] ; lea rax, [rax+rcx*2] ; ret
    #[cfg(target_arch = "x86_64")]
    const CODE: [u8; 13] = [
        0x48, 0x8b, 0x47, 0x10, 0x48, 0x8d, 0x48, 0xfc, 0x48, 0x8d, 0x04, 0x48, 0xc3,
    ];
    /// What the patched function starts with.
    #[cfg(target_arch = "x86_64")]
    const JUMP: [u8; 1] = [0xe9];
    /// `ret`.
    #[cfg(target_arch = "x86_64")]
    const RETURN: [u8; 1] = [0xc3];

    /// A function that computes the same:
    /// ldr x8, [x0, #16] ; sub x9, x8, #4 ; add x0, x8, x9, lsl #1 ; ret
    #[cfg(target_arch = "aarch64")]
    const CODE: [u8; 16] = [
        0x08, 0x08, 0x40, 0xf9, 0x09, 0x11, 0x00, 0xd1, 0x00, 0x05, 0x09, 0x8b, 0xc0, 0x03, 0x5f,
        0xd6,
    ];
    /// `ret`.
    #[cfg(target_arch = "aarch64")]
    const RETURN: [u8; 4] = [0xc0, 0x03, 0x5f, 0xd6];

    /// Whether the bytes at `function` are the patch's jump.
    fn is_jump(function: usize) -> bool {
        #[cfg(target_arch = "x86_64")]
        // SAFETY: the function's page is mapped and readable.
        return unsafe { *(function as *const u8) } == JUMP[0];
        #[cfg(target_arch = "aarch64")]
        // SAFETY: as above. The top six bits of a `b` are 000101.
        return unsafe { *(function as *const u32) } >> 26 == 0b00_0101;
    }

    /// Builds the function in its own executable page.
    fn build_function() -> (usize, usize) {
        let page = page_size();
        // SAFETY: a fresh anonymous mapping, checked, written within its bounds, then
        // made executable. It is never unmapped: the test process ends first.
        unsafe {
            let memory = libc::mmap(
                ptr::null_mut(),
                page,
                libc::PROT_READ | libc::PROT_WRITE,
                libc::MAP_PRIVATE | libc::MAP_ANONYMOUS,
                -1,
                0,
            );
            assert_ne!(memory, libc::MAP_FAILED);
            ptr::copy_nonoverlapping(CODE.as_ptr(), memory.cast(), CODE.len());
            assert_eq!(
                libc::mprotect(memory, page, libc::PROT_READ | libc::PROT_EXEC),
                0
            );
            (memory as usize, CODE.len())
        }
    }

    fn call(function: usize, shared: u64) -> u64 {
        let object = [0xaaaa, 0xbbbb, shared, 0xdddd];
        // SAFETY: `function` is the function `build_function` assembled, patched or not.
        let function: extern "C" fn(*const u64) -> u64 = unsafe { std::mem::transmute(function) };
        function(object.as_ptr())
    }

    #[test]
    fn a_patched_function_reaches_the_hook_and_still_gives_the_same_answer() {
        let (function, len) = build_function();
        let expected = |shared: u64| shared.wrapping_add(shared.wrapping_sub(4).wrapping_mul(2));
        assert_eq!(call(function, 40), expected(40));
        assert_eq!(CALLS.load(Ordering::SeqCst), 0);

        // SAFETY: `function` is a complete function of `len` bytes.
        let prepared =
            unsafe { Prepared::new(function, len, counting_hook as *const () as usize) }.unwrap();
        ORIGINAL.store(prepared.original(), Ordering::SeqCst);
        // Prepared, not committed: the function is untouched.
        assert_eq!(call(function, 40), expected(40));
        assert_eq!(CALLS.load(Ordering::SeqCst), 0);

        // SAFETY: only this test calls the function, and it sits in its own page.
        let patch = unsafe { prepared.commit() }.unwrap();
        for (calls, shared) in [0, 2, 40, u64::MAX].into_iter().enumerate() {
            assert_eq!(call(function, shared), expected(shared));
            assert_eq!(CALLS.load(Ordering::SeqCst), calls + 1);
        }
        // The function now starts with a jump and the page is executable but not
        // writable.
        assert!(is_jump(function));
        assert!(is_plain_code(function));

        // SAFETY: as for commit.
        unsafe { patch.remove() }.unwrap();
        assert_eq!(call(function, 40), expected(40));
        assert_eq!(CALLS.load(Ordering::SeqCst), 4);
        assert!(!is_jump(function));
        // SAFETY: the function's page is mapped and readable.
        let restored = unsafe { std::slice::from_raw_parts(function as *const u8, CODE.len()) };
        assert_eq!(restored, CODE);
    }

    #[test]
    fn memory_that_is_not_plain_code_is_refused() {
        let data = CODE;
        // SAFETY: the bytes are readable; they are on the stack, which isn't code.
        let refused = unsafe { Prepared::new(data.as_ptr() as usize, data.len(), 0x1000) };
        assert_eq!(refused.err(), Some(Refusal::NotCode));
    }

    #[test]
    fn a_function_that_cannot_be_relocated_leaves_nothing_behind() {
        // A function that is just `ret`: nothing can be displaced.
        let page = page_size();
        // SAFETY: as in `build_function`.
        let function = unsafe {
            let memory = libc::mmap(
                ptr::null_mut(),
                page,
                libc::PROT_READ | libc::PROT_WRITE,
                libc::MAP_PRIVATE | libc::MAP_ANONYMOUS,
                -1,
                0,
            );
            assert_ne!(memory, libc::MAP_FAILED);
            ptr::copy_nonoverlapping(RETURN.as_ptr(), memory.cast(), RETURN.len());
            assert_eq!(
                libc::mprotect(memory, page, libc::PROT_READ | libc::PROT_EXEC),
                0
            );
            memory as usize
        };
        // SAFETY: one readable instruction at `function`.
        let refused = unsafe { Prepared::new(function, RETURN.len(), 0x1000) };
        assert_eq!(
            refused.err(),
            Some(Refusal::Unsupported {
                offset: 0,
                what: "a return"
            })
        );
        // SAFETY: the page is mapped and readable.
        assert_eq!(unsafe { *(function as *const u8) }, RETURN[0]);
    }

    #[cfg(target_arch = "aarch64")]
    static GUARDED_CALLS: AtomicUsize = AtomicUsize::new(0);
    #[cfg(target_arch = "aarch64")]
    static GUARDED_ORIGINAL: AtomicUsize = AtomicUsize::new(0);

    /// The stand-in hook of the guarded function's test, with counters of its own.
    #[cfg(target_arch = "aarch64")]
    extern "C" fn guarded_hook(object: *const u64) -> u64 {
        GUARDED_CALLS.fetch_add(1, Ordering::SeqCst);
        // SAFETY: as in `counting_hook`.
        let original: extern "C" fn(*const u64) -> u64 =
            unsafe { std::mem::transmute(GUARDED_ORIGINAL.load(Ordering::SeqCst)) };
        original(object)
    }

    /// A function built with branch protection, in a page that enforces it: a call
    /// through a pointer has to land on the `bti c` it starts with, so the patch must
    /// leave that instruction where it is and the page as guarded as it was.
    #[cfg(target_arch = "aarch64")]
    #[test]
    fn a_guarded_function_keeps_its_landing_pad_and_its_guard() {
        /// `PROT_BTI`.
        const GUARDED: libc::c_int = 0x10;
        /// bti c ; ldr x8, [x0, #16] ; sub x9, x8, #4 ; add x0, x8, x9, lsl #1 ; ret
        const MARKED: [u32; 5] = [
            0xd503_245f,
            0xf940_0808,
            0xd100_1109,
            0x8b09_0500,
            0xd65f_03c0,
        ];
        let page = page_size();
        // SAFETY: as in `build_function`.
        let function = unsafe {
            let memory = libc::mmap(
                ptr::null_mut(),
                page,
                libc::PROT_READ | libc::PROT_WRITE,
                libc::MAP_PRIVATE | libc::MAP_ANONYMOUS,
                -1,
                0,
            );
            assert_ne!(memory, libc::MAP_FAILED);
            ptr::copy_nonoverlapping(MARKED.as_ptr(), memory.cast(), MARKED.len());
            let guarded = libc::PROT_READ | libc::PROT_EXEC | GUARDED;
            if libc::mprotect(memory, page, guarded) != 0 {
                // This processor or kernel has no branch target identification, so
                // there is no guard to keep.
                eprintln!("skipped: no PROT_BTI here (errno {})", errno());
                return;
            }
            memory as usize
        };
        let len = MARKED.len() * 4;
        let word = |index: usize| {
            // SAFETY: the function's page is mapped and readable.
            unsafe { *(function as *const u32).add(index) }
        };
        let expected = |shared: u64| shared.wrapping_add(shared.wrapping_sub(4).wrapping_mul(2));
        // What the kernel says the page's protection is. On an aarch64 machine it
        // includes the guard. Under qemu-user it doesn't: the emulator keeps the guard
        // to itself and the host's kernel has never heard of it, so there the checks
        // below only say that nothing changed.
        let protection = arch::executable(function);
        assert_eq!(call(function, 40), expected(40));

        // SAFETY: `function` is a complete function of `len` bytes.
        let prepared =
            unsafe { Prepared::new(function, len, guarded_hook as *const () as usize) }.unwrap();
        GUARDED_ORIGINAL.store(prepared.original(), Ordering::SeqCst);
        // SAFETY: only this test calls the function, and it sits in its own page.
        let patch = unsafe { prepared.commit() }.unwrap();
        for (calls, shared) in [0, 2, 40, u64::MAX].into_iter().enumerate() {
            assert_eq!(call(function, shared), expected(shared));
            assert_eq!(GUARDED_CALLS.load(Ordering::SeqCst), calls + 1);
        }
        // The landing pad is where it was, the jump is the instruction after it, and
        // the page is still guarded.
        assert_eq!(word(0), MARKED[0]);
        assert_eq!(word(1) >> 26, 0b00_0101);
        assert_eq!(arch::executable(function), protection);
        assert!(is_plain_code(function));

        // SAFETY: as for commit.
        unsafe { patch.remove() }.unwrap();
        assert_eq!(call(function, 40), expected(40));
        assert_eq!(GUARDED_CALLS.load(Ordering::SeqCst), 4);
        assert_eq!((0..MARKED.len()).map(word).collect::<Vec<_>>(), MARKED);
        assert_eq!(arch::executable(function), protection);
    }
}
