//! Finds interpreter functions by name and reads their first instructions.
//!
//! The tap hooks functions the interpreter exports (DESIGN.md §6.6). Before it can
//! patch one it has to find it and look at the machine code it starts with; this
//! module does both and changes nothing.

use std::ffi::CString;

/// The most bytes [`entry_bytes`] reads from the start of a function.
pub const MAX_ENTRY_BYTES: usize = 64;

/// Returns the address of the exported symbol `name` in the running process.
///
/// Searches every object loaded into the process, the executable first, the way
/// `dlsym(RTLD_DEFAULT, …)` does. That order matters: some Python builds link the
/// interpreter into the `python` executable itself, with no `libpython` to name.
///
/// Returns `None` when no loaded object exports `name`, or when `name` holds a NUL
/// byte and so can't be a symbol name.
///
/// # Examples
///
/// ```
/// use stinter_tap::symbols::symbol_address;
///
/// assert!(symbol_address("malloc").is_some());
/// assert!(symbol_address("stinter_no_such_symbol").is_none());
/// ```
#[must_use]
pub fn symbol_address(name: &str) -> Option<usize> {
    let name = CString::new(name).ok()?;
    // SAFETY: `name` is a NUL-terminated string that outlives the call, and
    // `RTLD_DEFAULT` is a pseudo-handle `dlsym` always accepts.
    let address = unsafe { libc::dlsym(libc::RTLD_DEFAULT, name.as_ptr()) };
    (!address.is_null()).then_some(address as usize)
}

/// Returns the first bytes of machine code of the exported function `name`.
///
/// Reads up to `len` bytes, but never past the end of the memory page the function
/// starts in, so the result is shorter than `len` for a function that starts within
/// `len` bytes of a page boundary. `len` of 0 gives an empty vector.
///
/// Returns `None` when [`symbol_address`] can't find `name`, or when `len` is more
/// than [`MAX_ENTRY_BYTES`].
///
/// `name` must be a function, or at least a symbol in readable memory. Every symbol
/// an ELF object exports on Linux is, so this is safe to call with any name there.
///
/// # Examples
///
/// ```
/// use stinter_tap::symbols::entry_bytes;
///
/// let code = entry_bytes("malloc", 4).expect("libc exports malloc");
/// assert!(code.len() <= 4);
/// ```
#[must_use]
pub fn entry_bytes(name: &str, len: usize) -> Option<Vec<u8>> {
    if len > MAX_ENTRY_BYTES {
        return None;
    }
    let address = symbol_address(name)?;
    let readable = len.min(bytes_left_in_page(address));
    // SAFETY: `address` is the first byte of a symbol the dynamic loader mapped, so
    // the page holding it is mapped and, for an ELF text or data segment on Linux,
    // readable. `readable` stops at the end of that page. The bytes are copied out
    // before anything else can run.
    let code = unsafe { std::slice::from_raw_parts(address as *const u8, readable) };
    Some(code.to_vec())
}

/// Returns how many bytes lie between `address` and the end of its memory page.
fn bytes_left_in_page(address: usize) -> usize {
    // SAFETY: `sysconf` reads a system constant and touches no memory of ours.
    let reported = unsafe { libc::sysconf(libc::_SC_PAGESIZE) };
    // A failed call reports -1; fall back to the smallest page Linux uses.
    let page = usize::try_from(reported).unwrap_or(4096);
    page - address % page
}

/// Returns the size, in bytes, of the function that starts at `address`.
///
/// The size is the one the dynamic symbol table records, so it covers the function's
/// own body and not any part the compiler moved elsewhere.
///
/// Returns `None` when no exported symbol starts exactly there, or its size isn't
/// recorded.
///
/// # Examples
///
/// ```
/// use stinter_tap::symbols::{symbol_address, symbol_size};
///
/// let malloc = symbol_address("malloc").unwrap();
/// assert!(symbol_size(malloc).unwrap() > 0);
/// assert!(symbol_size(malloc + 1).is_none());
/// ```
#[must_use]
pub fn symbol_size(address: usize) -> Option<usize> {
    /// glibc's `RTLD_DL_SYMENT`: ask `dladdr1` for the symbol table entry.
    const SYMBOL_ENTRY: libc::c_int = 1;
    let mut info = std::mem::MaybeUninit::<libc::Dl_info>::uninit();
    let mut entry: *mut libc::c_void = std::ptr::null_mut();
    // SAFETY: `info` and `entry` are valid for writes, and dladdr1 only looks the
    // address up in the loader's tables; it never reads the address itself.
    let found = unsafe {
        libc::dladdr1(
            address as *const libc::c_void,
            info.as_mut_ptr(),
            &raw mut entry,
            SYMBOL_ENTRY,
        )
    };
    if found == 0 || entry.is_null() {
        return None;
    }
    // SAFETY: dladdr1 returned non-zero, so it filled `info`.
    let info = unsafe { info.assume_init() };
    if info.dli_saddr as usize != address {
        return None;
    }
    // SAFETY: with RTLD_DL_SYMENT a non-null `entry` points at the matching entry of a
    // loaded object's symbol table, which stays mapped while the object is loaded.
    let size = unsafe { (*entry.cast::<libc::Elf64_Sym>()).st_size } as usize;
    (size > 0).then_some(size)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn finds_a_symbol_libc_exports() {
        assert!(symbol_address("malloc").is_some());
    }

    #[test]
    fn unknown_symbol_is_none() {
        assert_eq!(symbol_address("stinter_no_such_symbol"), None);
    }

    #[test]
    fn name_with_a_nul_byte_is_none() {
        assert_eq!(symbol_address("mal\0loc"), None);
    }

    #[test]
    fn entry_bytes_reads_what_was_asked_for() {
        let code = entry_bytes("malloc", 8).expect("libc exports malloc");
        assert!(!code.is_empty() && code.len() <= 8);
    }

    #[test]
    fn entry_bytes_of_zero_length_is_empty() {
        assert_eq!(entry_bytes("malloc", 0), Some(Vec::new()));
    }

    #[test]
    fn entry_bytes_refuses_more_than_the_cap() {
        assert_eq!(entry_bytes("malloc", MAX_ENTRY_BYTES + 1), None);
    }

    #[test]
    fn entry_bytes_of_unknown_symbol_is_none() {
        assert_eq!(entry_bytes("stinter_no_such_symbol", 8), None);
    }

    #[test]
    fn page_arithmetic_stops_at_the_boundary() {
        // Address 0 starts a page, so what is left there is the whole page.
        let page = bytes_left_in_page(0);
        assert!(page.is_power_of_two());
        assert_eq!(bytes_left_in_page(page - 1), 1);
        assert_eq!(bytes_left_in_page(page), page);
    }
}
