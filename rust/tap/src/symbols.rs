//! Finds interpreter functions by name, reads their first instructions, and names the
//! function an address belongs to.
//!
//! The tap hooks functions the interpreter exports (DESIGN.md §6.6). Before it can
//! patch one it has to find it and look at the machine code it starts with. Going the
//! other way, a sampled call's return address becomes the name of the C function that
//! dropped the reference (DESIGN.md §4.4). Nothing here changes the process.

use std::collections::HashMap;
use std::ffi::{CStr, CString};
use std::fs;
use std::sync::{Arc, LazyLock, Mutex, PoisonError};

use object::{Object, ObjectSymbol, SymbolKind};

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

/// One function in a file's symbol table: where it starts, its length, its name.
type Function = (u64, u64, String);

/// A loaded file that holds some address.
struct Module {
    /// What the loader added to the file's own addresses when it mapped it.
    bias: usize,
    /// The file to read the symbol table from.
    path: String,
}

/// What [`find_module`] hands to its callback.
struct Search {
    address: usize,
    found: Option<Module>,
}

/// `dl_iterate_phdr`'s callback: stops at the loaded object with `address` in one of
/// its mapped segments.
unsafe extern "C" fn visit_module(
    info: *mut libc::dl_phdr_info,
    _size: libc::size_t,
    data: *mut libc::c_void,
) -> libc::c_int {
    // SAFETY: the loader passes a valid `info` for the duration of the call, and `data`
    // is the `Search` that `find_module` passed in, which outlives the iteration.
    let (info, search) = unsafe { (&*info, &mut *data.cast::<Search>()) };
    if info.dlpi_phdr.is_null() {
        return 0;
    }
    // SAFETY: the loader's program header table has `dlpi_phnum` entries.
    let headers = unsafe { std::slice::from_raw_parts(info.dlpi_phdr, info.dlpi_phnum.into()) };
    let bias = info.dlpi_addr as usize;
    let holds = headers.iter().any(|header| {
        let start = bias.wrapping_add(header.p_vaddr as usize);
        header.p_type == libc::PT_LOAD
            && (start..start.wrapping_add(header.p_memsz as usize)).contains(&search.address)
    });
    if !holds {
        return 0;
    }
    let name = if info.dlpi_name.is_null() {
        String::new()
    } else {
        // SAFETY: a non-null `dlpi_name` is a NUL-terminated string the loader owns.
        unsafe { CStr::from_ptr(info.dlpi_name) }
            .to_string_lossy()
            .into_owned()
    };
    search.found = Some(Module {
        bias,
        // The loader gives the program itself an empty name.
        path: if name.is_empty() {
            "/proc/self/exe".into()
        } else {
            name
        },
    });
    1
}

/// Finds the loaded file whose mapped segments hold `address`.
fn find_module(address: usize) -> Option<Module> {
    let mut search = Search {
        address,
        found: None,
    };
    // SAFETY: the callback only reads what the loader hands it and writes to `search`,
    // which lives until the call returns.
    unsafe { libc::dl_iterate_phdr(Some(visit_module), (&raw mut search).cast()) };
    search.found
}

/// Reads every function out of a file's symbol tables, sorted by address.
///
/// The full table (`.symtab`) names the file's private functions too; a stripped file
/// has only its exported ones (`.dynsym`). A file that can't be read gives none.
fn read_functions(path: &str) -> Vec<Function> {
    let Ok(bytes) = fs::read(path) else {
        return Vec::new();
    };
    let Ok(file) = object::File::parse(&*bytes) else {
        return Vec::new();
    };
    let mut functions: Vec<Function> = file
        .symbols()
        .chain(file.dynamic_symbols())
        .filter(|symbol| symbol.kind() == SymbolKind::Text && symbol.size() > 0)
        .filter_map(|symbol| Some((symbol.address(), symbol.size(), symbol.name().ok()?.into())))
        .collect();
    // Where two names share an address, keep the one a person would write: fewer
    // leading underscores, then the shorter.
    functions.sort_unstable_by(|a, b| {
        let underscores = |name: &str| name.len() - name.trim_start_matches('_').len();
        (a.0, underscores(&a.2), a.2.len(), &a.2).cmp(&(b.0, underscores(&b.2), b.2.len(), &b.2))
    });
    functions.dedup_by_key(|function| function.0);
    functions
}

/// The function among `functions` (sorted by address) that holds `address`.
fn lookup(functions: &[Function], address: u64) -> Option<&str> {
    let after = functions.partition_point(|function| function.0 <= address);
    let (start, size, name) = functions.get(after.checked_sub(1)?)?;
    (address - start < *size).then_some(name.as_str())
}

/// The file the code at `address` was loaded from, as the loader names it; the
/// program itself is `/proc/self/exe`. None when no loaded file holds the address.
#[must_use]
pub fn file_of(address: usize) -> Option<String> {
    find_module(address).map(|module| module.path)
}

/// A symbol's name as its author wrote it: without the suffixes compilers and binary
/// optimisers add for the parts they split off (`.cold`, `.warm`, `.part.0`,
/// `.constprop.0`, `.isra.0`).
pub(crate) fn plain_name(symbol: &str) -> &str {
    match symbol.find('.') {
        Some(dot) if dot > 0 => &symbol[..dot],
        _ => symbol,
    }
}

/// Every file's functions, read once.
static FUNCTIONS: LazyLock<Mutex<HashMap<String, Arc<Vec<Function>>>>> =
    LazyLock::new(Mutex::default);

/// Names the function whose machine code holds `address`.
///
/// Reads the symbol table of the file the address was loaded from, the interpreter's
/// private functions included, so a return address inside `partial_vectorcall` gives
/// `"partial_vectorcall"`. The first lookup in a file reads the whole file; call this
/// when writing a report, never while the program is being sampled.
///
/// Returns `None` when the address isn't in a loaded file, or no function there
/// covers it.
///
/// # Examples
///
/// ```
/// use stinter_tap::symbols::{function_at, symbol_address};
///
/// let inside_getpid = symbol_address("getpid").unwrap() + 1;
/// assert!(function_at(inside_getpid).unwrap().ends_with("getpid"));
/// assert!(function_at(8).is_none());
/// ```
#[must_use]
pub fn function_at(address: usize) -> Option<String> {
    let module = find_module(address)?;
    let functions = {
        let mut cache = FUNCTIONS.lock().unwrap_or_else(PoisonError::into_inner);
        Arc::clone(
            cache
                .entry(module.path.clone())
                .or_insert_with(|| Arc::new(read_functions(&module.path))),
        )
    };
    let in_file = address.checked_sub(module.bias)? as u64;
    lookup(&functions, in_file).map(|name| plain_name(name).to_owned())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn lookup_finds_the_function_that_covers_an_address() {
        let functions = [
            (0x100, 0x20, String::from("first")),
            (0x200, 0x10, String::from("second")),
        ];
        assert_eq!(lookup(&functions, 0x100), Some("first"));
        assert_eq!(lookup(&functions, 0x11f), Some("first"));
        // Past the end of one function and before the next: nobody's.
        assert_eq!(lookup(&functions, 0x120), None);
        assert_eq!(lookup(&functions, 0x20f), Some("second"));
        assert_eq!(lookup(&functions, 0xff), None);
        assert_eq!(lookup(&[], 0x100), None);
    }

    #[test]
    fn plain_name_drops_what_the_compiler_added() {
        for (symbol, plain) in [
            ("partial_vectorcall", "partial_vectorcall"),
            ("partial_vectorcall.cold", "partial_vectorcall"),
            ("partial_vectorcall.warm", "partial_vectorcall"),
            (
                "_PyEval_EvalFrameDefault.part.0.constprop.0",
                "_PyEval_EvalFrameDefault",
            ),
            (".hidden", ".hidden"),
        ] {
            assert_eq!(plain_name(symbol), plain);
        }
    }

    #[test]
    fn names_this_test_binary_s_own_functions_and_libc_s() {
        // A private function of the test binary: found through its full symbol table.
        let here = function_at(lookup as *const () as usize + 4).unwrap();
        assert!(here.contains("lookup"), "{here}");
        let malloc = function_at(symbol_address("malloc").unwrap() + 1).unwrap();
        assert!(malloc.ends_with("malloc"), "{malloc}");
        assert_eq!(function_at(8), None);
    }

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
