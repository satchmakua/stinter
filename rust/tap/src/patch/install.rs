//! Writing the patch into the running process, and taking it out again.
//!
//! The function's entry gets a 5-byte jump to a page mapped within reach. That page
//! holds two things: a *gate*, an indirect jump to the hook (which lives in the tap's
//! own library, usually too far for a 32-bit jump), and the *original*, the displaced
//! instructions followed by a jump back into the function.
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
use super::x86_64::{JUMP_LEN, check_body, relocate};

/// The gate: `jmp qword ptr [rip+0]`, two bytes of padding, then the address.
const GATE_LEN: usize = 16;

/// Bytes of the entry the relocator is shown: the longest instruction is 15 bytes, so a
/// 5-byte jump never displaces more than 4 + 15.
const ENTRY_BYTES: usize = 20;

/// How far from the function the nearby page may be. Well inside a 32-bit jump's reach,
/// which leaves room for the displaced instructions' own targets.
const NEARBY: usize = 1 << 30;

/// A patch that has been worked out and whose nearby page is in place, but whose jump
/// isn't written yet. The function still runs untouched.
#[derive(Debug)]
pub struct Prepared {
    target: *mut u8,
    displaced: usize,
    page: *mut u8,
}

/// A patch that is in place.
#[derive(Debug)]
pub struct Patch {
    target: *mut u8,
    displaced: usize,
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
            protect(target, bytes.len(), libc::PROT_READ | libc::PROT_EXEC)
        })
    };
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
        let entry = &body[..body.len().min(ENTRY_BYTES)];
        let page = map_nearby(target).ok_or(Refusal::NoRoomNearby)?;
        let build = || {
            let original = page as u64 + GATE_LEN as u64;
            let relocated = relocate(entry, target as u64, original)?;
            check_body(body, target as u64, relocated.displaced)?;
            let mut gate = [0xcc; GATE_LEN];
            gate[..6].copy_from_slice(&[0xff, 0x25, 0x02, 0x00, 0x00, 0x00]);
            gate[8..].copy_from_slice(&(hook as u64).to_le_bytes());
            // SAFETY: the page is a fresh, writable mapping of at least a page, and the
            // gate plus at most 19 + 15 + 5 bytes of code fit in it many times over.
            unsafe {
                ptr::copy_nonoverlapping(gate.as_ptr(), page, GATE_LEN);
                ptr::copy_nonoverlapping(
                    relocated.code.as_ptr(),
                    page.add(GATE_LEN),
                    relocated.code.len(),
                );
                protect(page, page_size(), libc::PROT_READ | libc::PROT_EXEC)?;
            }
            Ok(relocated.displaced)
        };
        match build() {
            Ok(displaced) => Ok(Self {
                target: target as *mut u8,
                displaced,
                page,
            }),
            Err(refusal) => {
                // SAFETY: the page is the mapping made above and nothing points into it.
                unsafe { libc::munmap(page.cast(), page_size()) };
                Err(refusal)
            }
        }
    }

    /// The address to call or jump to in order to run the function as it was: the
    /// displaced instructions, then the rest of the function.
    #[must_use]
    pub fn original(&self) -> usize {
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
        // SAFETY: `displaced` bytes at the target were readable when `new` decoded them.
        unsafe { ptr::copy_nonoverlapping(self.target, saved.as_mut_ptr(), self.displaced) };
        // jmp rel32 to the gate, then breakpoints over the rest of the displaced bytes:
        // nothing may land there, and if something does it stops at once.
        let mut jump = [0xcc; ENTRY_BYTES];
        let distance = self.page as i64 - (self.target as i64 + JUMP_LEN as i64);
        let distance = i32::try_from(distance).map_err(|_| Refusal::OutOfReach)?;
        jump[0] = 0xe9;
        jump[1..JUMP_LEN].copy_from_slice(&distance.to_le_bytes());
        // SAFETY: the caller promises no other thread is in these bytes and that this
        // code isn't in the same page.
        unsafe { write_code(self.target, &jump[..self.displaced])? };
        Ok(Patch {
            target: self.target,
            displaced: self.displaced,
            saved,
            page: self.page,
        })
    }
}

impl Patch {
    /// The address that runs the function as it was. See [`Prepared::original`].
    #[must_use]
    pub fn original(&self) -> usize {
        self.page as usize + GATE_LEN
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
        unsafe { write_code(self.target, &self.saved[..self.displaced]) }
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

    /// Builds, in its own executable page, a function that starts with CPython 3.15.2's
    /// `_Py_DecRefShared` entry and then returns what those instructions computed.
    fn build_function() -> (usize, usize) {
        // mov rax, [rdi+0x10] ; lea rcx, [rax-4] ; lea rax, [rax+rcx*2] ; ret
        const CODE: [u8; 13] = [
            0x48, 0x8b, 0x47, 0x10, 0x48, 0x8d, 0x48, 0xfc, 0x48, 0x8d, 0x04, 0x48, 0xc3,
        ];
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
        // The first byte is now a jump and the page is executable but not writable.
        // SAFETY: the function's page is mapped and readable.
        assert_eq!(unsafe { *(function as *const u8) }, 0xe9);
        assert!(is_plain_code(function));

        // SAFETY: as for commit.
        unsafe { patch.remove() }.unwrap();
        assert_eq!(call(function, 40), expected(40));
        assert_eq!(CALLS.load(Ordering::SeqCst), 4);
        // SAFETY: as above.
        assert_eq!(unsafe { *(function as *const u8) }, 0x48);
    }

    #[test]
    fn memory_that_is_not_plain_code_is_refused() {
        let data = [0x48u8, 0x8b, 0x47, 0x10, 0x48, 0x8d, 0x48, 0xfc, 0xc3];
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
            *memory.cast::<u8>() = 0xc3;
            assert_eq!(
                libc::mprotect(memory, page, libc::PROT_READ | libc::PROT_EXEC),
                0
            );
            memory as usize
        };
        // SAFETY: one readable byte of code at `function`.
        let refused = unsafe { Prepared::new(function, 1, 0x1000) };
        assert_eq!(
            refused.err(),
            Some(Refusal::Unsupported {
                offset: 0,
                what: "a return"
            })
        );
        // SAFETY: the page is mapped and readable.
        assert_eq!(unsafe { *(function as *const u8) }, 0xc3);
    }
}
