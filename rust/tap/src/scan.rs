//! Looking through the interpreter's machine code for copies of the shared decrement
//! that the tap can't see.
//!
//! The tap hooks one function, `_Py_DecRefShared`. A compiler that optimises across
//! the whole interpreter may put a copy of that function's loop straight into a caller
//! instead of calling it, and a reference dropped there never reaches the hook
//! (DESIGN.md §9). This module reads the interpreter's file and looks, function by
//! function, for the shape of that loop:
//!
//! ```text
//! shared = object->ob_ref_shared            the word at offset 16
//! new    = shared < 2 ? QUEUED : shared - 4
//! compare-and-swap(&object->ob_ref_shared, shared, new)
//! ```
//!
//! Three things close together mark it: 4 subtracted from a register, a register
//! compared with 2 (or 1), and a compare-and-swap of a word at offset 16. An increment
//! adds instead of subtracting, and the interpreter's other compare-and-swaps of that
//! word don't test it against 2 first, so neither matches. It is a search for a shape, not
//! a proof: a copy compiled some other way would be missed, and the report says "found",
//! not "all".
//!
//! Nothing here runs the code it reads or touches the running interpreter.

use std::fs;

use object::{Architecture, Object, ObjectSection, ObjectSymbol, SectionKind, SymbolKind};

use crate::symbols::plain_name;

/// How many instructions before a compare-and-swap the rest of the shape may sit. In
/// the builds read so far it is within 7.
const WINDOW: usize = 12;

/// The interpreter's own homes for the loop: the hooked function, and the variant debug
/// builds call, which a release build still carries and never calls.
const AT_HOME: [&str; 2] = ["_Py_DecRefShared", "_Py_DecRefSharedDebug"];

/// A function that holds a copy of the decrement's loop.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Copy {
    /// The function's name, without the suffix a compiler gives a part it split off.
    pub function: String,
    /// How many compare-and-swaps in it have the shape.
    pub sites: usize,
}

/// What a look through one file found.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Scan {
    /// How many functions were read.
    pub functions: usize,
    /// The functions, other than the interpreter's own homes for it, that hold a copy
    /// of the decrement's loop, in address order.
    pub copies: Vec<Copy>,
}

/// Why a file couldn't be looked through.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Unread {
    /// The file couldn't be opened or isn't an object file.
    NoFile,
    /// The file is for a processor this build of the tap has no reader for.
    Processor,
    /// The file names none of its functions.
    NoFunctions,
    /// The file names only the functions it exports, as a stripped one does. The
    /// functions that carry the loop in the builds read so far are mostly not exported,
    /// so finding none among the rest would say nothing.
    OnlyExported,
}

impl std::fmt::Display for Unread {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(match self {
            Self::NoFile => "the interpreter's file can't be read",
            Self::Processor => "this build of the tap can't read that processor's code",
            Self::NoFunctions => "the interpreter's file names none of its functions",
            Self::OnlyExported => "the interpreter's file names only the functions it exports",
        })
    }
}

/// The aarch64 reader. It is arithmetic on instruction words, so it is built for every
/// processor and tested wherever the tests run.
pub mod aarch64 {
    use super::WINDOW;

    /// `sub xd, xn, #4`, 64-bit, the immediate not shifted.
    fn subtracts_four(word: u32) -> bool {
        word & 0xffc0_0000 == 0xd100_0000 && (word >> 10) & 0xfff == 4
    }

    /// `cmp xn, #2` or `cmp xn, #1`: a 64-bit `subs` into the zero register.
    fn compares_with_two(word: u32) -> bool {
        word & 0xffc0_0000 == 0xf100_0000
            && word & 0x1f == 31
            && matches!((word >> 10) & 0xfff, 1 | 2)
    }

    /// `add xd, xn, #16`, 64-bit: the address of the word at offset 16.
    fn adds_sixteen(word: u32) -> bool {
        word & 0xffc0_0000 == 0x9100_0000 && (word >> 10) & 0xfff == 16
    }

    /// The 64-bit compare-and-swap instruction, in any of its four orderings.
    fn is_cas(word: u32) -> bool {
        word & 0xffa0_7c00 == 0xc8a0_7c00
    }

    /// The 64-bit store that ends a load-and-store-exclusive loop, `stxr` or `stlxr`.
    fn is_exclusive_store(word: u32) -> bool {
        word & 0xffe0_7c00 == 0xc800_7c00
    }

    /// Where a `bl` at `address` goes, if `word` is one.
    fn call_target(word: u32, address: u64) -> Option<u64> {
        if word & 0xfc00_0000 != 0x9400_0000 {
            return None;
        }
        // Sign-extend the 26-bit word offset.
        let words = i64::from((word << 6).cast_signed() >> 6);
        Some(address.wrapping_add_signed(words * 4))
    }

    /// The offsets in `code` of the compare-and-swaps that have the decrement's shape.
    ///
    /// `code` is one function's instructions and `address` is where it starts.
    /// `is_helper` says whether an address is one of the compiler's out-of-line
    /// compare-and-swap helpers for 64-bit words (`__aarch64_cas8_*`), which is how a
    /// build that must run on processors without the instruction does it.
    #[must_use]
    pub fn copies(code: &[u8], address: u64, is_helper: &dyn Fn(u64) -> bool) -> Vec<usize> {
        let words: Vec<u32> = code
            .chunks_exact(4)
            .map(|bytes| u32::from_le_bytes([bytes[0], bytes[1], bytes[2], bytes[3]]))
            .collect();
        let mut found = Vec::new();
        for (index, &word) in words.iter().enumerate() {
            let swaps = is_cas(word)
                || is_exclusive_store(word)
                || call_target(word, address + 4 * index as u64).is_some_and(is_helper);
            if !swaps {
                continue;
            }
            let before = &words[index.saturating_sub(WINDOW)..index];
            if before.iter().any(|&word| subtracts_four(word))
                && before.iter().any(|&word| compares_with_two(word))
                && before.iter().any(|&word| adds_sixteen(word))
            {
                found.push(4 * index);
            }
        }
        found
    }
}

/// The x86-64 reader.
#[cfg(target_arch = "x86_64")]
pub mod x86_64 {
    use std::collections::VecDeque;

    use iced_x86::{Decoder, DecoderOptions, Instruction, Mnemonic, OpKind, Register};

    use super::WINDOW;

    /// Whether operand `operand` is a 64-bit general register.
    fn is_wide_register(instruction: &Instruction, operand: u32) -> bool {
        instruction.op_kind(operand) == OpKind::Register
            && instruction.op_register(operand).is_gpr64()
    }

    /// Whether operand 1 is the immediate `value`, however it is encoded.
    fn has_immediate(instruction: &Instruction, value: i64) -> bool {
        instruction
            .try_immediate(1)
            .is_ok_and(|immediate| immediate.cast_signed() == value)
    }

    /// `lea r, [r - 4]`, `sub r, 4` or `add r, -4`, on 64-bit registers.
    fn subtracts_four(instruction: &Instruction) -> bool {
        match instruction.mnemonic() {
            Mnemonic::Lea => {
                is_wide_register(instruction, 0)
                    && instruction.memory_base().is_gpr64()
                    && instruction.memory_index() == Register::None
                    && instruction.memory_displacement64().cast_signed() == -4
            }
            Mnemonic::Sub => is_wide_register(instruction, 0) && has_immediate(instruction, 4),
            Mnemonic::Add => is_wide_register(instruction, 0) && has_immediate(instruction, -4),
            _ => false,
        }
    }

    /// `cmp r, 2` or `cmp r, 1`, on a 64-bit register.
    fn compares_with_two(instruction: &Instruction) -> bool {
        instruction.mnemonic() == Mnemonic::Cmp
            && is_wide_register(instruction, 0)
            && (has_immediate(instruction, 2) || has_immediate(instruction, 1))
    }

    /// `lea base, [r + 16]`: the address of the word at offset 16, put in `base`.
    fn points_at_sixteen(instruction: &Instruction, base: Register) -> bool {
        instruction.mnemonic() == Mnemonic::Lea
            && instruction.op0_register() == base
            && instruction.memory_base().is_gpr64()
            && instruction.memory_index() == Register::None
            && instruction.memory_displacement64() == 16
    }

    /// `lock cmpxchg [r + 16], r`, on 64-bit registers, or `lock cmpxchg [r], r` where an
    /// instruction in `before` pointed `r` at offset 16, which is how GCC writes it.
    fn swaps_the_shared_count(instruction: &Instruction, before: &VecDeque<Instruction>) -> bool {
        instruction.mnemonic() == Mnemonic::Cmpxchg
            && instruction.has_lock_prefix()
            && instruction.op_kind(0) == OpKind::Memory
            && instruction.memory_base().is_gpr64()
            && instruction.memory_index() == Register::None
            && is_wide_register(instruction, 1)
            && match instruction.memory_displacement64() {
                16 => true,
                0 => before
                    .iter()
                    .any(|earlier| points_at_sixteen(earlier, instruction.memory_base())),
                _ => false,
            }
    }

    /// The offsets in `code` of the compare-and-swaps that have the decrement's shape.
    ///
    /// `code` is one function's instructions and `address` is where it starts.
    #[must_use]
    pub fn copies(code: &[u8], address: u64) -> Vec<usize> {
        let mut decoder = Decoder::with_ip(64, code, address, DecoderOptions::NONE);
        let mut before: VecDeque<Instruction> = VecDeque::with_capacity(WINDOW);
        let mut found = Vec::new();
        let mut instruction = Instruction::default();
        while decoder.can_decode() {
            decoder.decode_out(&mut instruction);
            if swaps_the_shared_count(&instruction, &before)
                && before.iter().any(subtracts_four)
                && before.iter().any(compares_with_two)
            {
                // The offset is inside `code`, whose length is a usize.
                found.push((instruction.ip() - address) as usize);
            }
            if before.len() == WINDOW {
                before.pop_front();
            }
            before.push_back(instruction);
        }
        found
    }
}

/// The sites in one function, read with the reader for `architecture`; None when this
/// build has no reader for it.
fn sites(
    architecture: Architecture,
    code: &[u8],
    address: u64,
    is_helper: &dyn Fn(u64) -> bool,
) -> Option<usize> {
    match architecture {
        Architecture::Aarch64 => Some(aarch64::copies(code, address, is_helper).len()),
        #[cfg(target_arch = "x86_64")]
        Architecture::X86_64 => {
            let _ = is_helper;
            Some(x86_64::copies(code, address).len())
        }
        _ => None,
    }
}

/// Looks through an object file's functions for copies of the decrement's loop.
///
/// # Errors
///
/// [`Unread`] when the bytes aren't an object file for a processor this build reads,
/// or the file names no functions to read, or only the ones it exports.
pub fn scan_bytes(bytes: &[u8]) -> Result<Scan, Unread> {
    let file = object::File::parse(bytes).map_err(|_| Unread::NoFile)?;
    let architecture = file.architecture();
    if sites(architecture, &[], 0, &|_| false).is_none() {
        return Err(Unread::Processor);
    }
    let named = |symbol: &object::Symbol<'_, '_>| {
        symbol.kind() == SymbolKind::Text && symbol.size() > 0 && symbol.section_index().is_some()
    };
    if !file.symbols().any(|symbol| named(&symbol)) {
        return Err(if file.dynamic_symbols().any(|symbol| named(&symbol)) {
            Unread::OnlyExported
        } else {
            Unread::NoFunctions
        });
    }
    // Every function the file names, once per address: a file's full table and its
    // exported one repeat each other.
    let mut functions: Vec<(u64, u64, &str, object::SectionIndex)> = file
        .symbols()
        .chain(file.dynamic_symbols())
        .filter(named)
        .filter_map(|symbol| {
            Some((
                symbol.address(),
                symbol.size(),
                symbol.name().ok()?,
                symbol.section_index()?,
            ))
        })
        .collect();
    functions.sort_unstable_by_key(|function| (function.0, function.2.len()));
    functions.dedup_by_key(|function| function.0);
    let helpers: Vec<u64> = functions
        .iter()
        .filter(|function| function.2.starts_with("__aarch64_cas8_"))
        .map(|function| function.0)
        .collect();
    let is_helper = |address: u64| helpers.binary_search(&address).is_ok();

    let mut copies: Vec<Copy> = Vec::new();
    let mut read = 0;
    for &(address, size, name, section) in &functions {
        let Ok(section) = file.section_by_index(section) else {
            continue;
        };
        if section.kind() != SectionKind::Text {
            continue;
        }
        let Ok(data) = section.data() else { continue };
        let Some(code) = address
            .checked_sub(section.address())
            .and_then(|start| usize::try_from(start).ok())
            .and_then(|start| data.get(start..start.checked_add(usize::try_from(size).ok()?)?))
        else {
            continue;
        };
        read += 1;
        let name = plain_name(name);
        let Some(found) = sites(architecture, code, address, &is_helper) else {
            continue;
        };
        if found == 0 || AT_HOME.contains(&name) {
            continue;
        }
        match copies.iter_mut().find(|copy| copy.function == name) {
            Some(copy) => copy.sites += found,
            None => copies.push(Copy {
                function: name.to_owned(),
                sites: found,
            }),
        }
    }
    Ok(Scan {
        functions: read,
        copies,
    })
}

/// Looks through the file at `path`. See [`scan_bytes`].
///
/// # Errors
///
/// [`Unread`], as for [`scan_bytes`], and when the file can't be opened.
pub fn scan_file(path: &str) -> Result<Scan, Unread> {
    let bytes = fs::read(path).map_err(|_| Unread::NoFile)?;
    scan_bytes(&bytes)
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Reads a fixture: hex bytes separated by whitespace, `#` lines are comments.
    fn fixture(text: &str) -> Vec<u8> {
        text.lines()
            .filter(|line| !line.starts_with('#'))
            .flat_map(str::split_whitespace)
            .map(|byte| u8::from_str_radix(byte, 16).expect("fixture bytes are hex"))
            .collect()
    }

    /// No sites. Spelled out because an empty array alone doesn't say what it holds.
    const NONE: [usize; 0] = [];

    fn words(words: &[u32]) -> Vec<u8> {
        words.iter().flat_map(|word| word.to_le_bytes()).collect()
    }

    /// Each aarch64 build's `_Py_DecRefShared`, where it sits in the build, and where
    /// the build's `__aarch64_cas8_acq_rel` does (`readelf -s`, 2026-12-08).
    const AARCH64_BUILDS: [(&str, u64, u64); 2] = [
        (
            include_str!("../fixtures/decrefshared-cpython-3.14.10-aarch64.hex"),
            0x75_c08c,
            0x10f_aa10,
        ),
        (
            include_str!("../fixtures/decrefshared-cpython-3.15.2-aarch64.hex"),
            0x79_85dc,
            0x115_6090,
        ),
    ];

    #[test]
    fn the_aarch64_builds_own_function_has_the_shape_twice() {
        for (text, address, helper) in AARCH64_BUILDS {
            let code = fixture(text);
            // The first try and the retry inside the loop.
            assert_eq!(
                aarch64::copies(&code, address, &|target| target == helper),
                [0x38, 0x64],
                "{address:#x}"
            );
            // Without knowing the helper there is no compare-and-swap to see.
            assert_eq!(aarch64::copies(&code, address, &|_| false), NONE);
        }
    }

    #[test]
    fn the_instruction_and_the_exclusive_store_count_as_a_compare_and_swap() {
        // add x2, x0, #16; sub x22, x21, #4; cmp x21, #2; then the swap.
        let lead = [0x9100_4002, 0xd100_12b6, 0xf100_0abf];
        // casal x0, x1, [x2]; cas x0, x1, [x2]; stlxr w9, x1, [x2]; stxr w9, x1, [x2]
        for swap in [0xc8e0_fc41, 0xc8a0_7c41, 0xc809_fc41, 0xc809_7c41] {
            let code = words(&[lead[0], lead[1], lead[2], swap]);
            assert_eq!(aarch64::copies(&code, 0, &|_| false), [12], "{swap:#x}");
        }
        // cmp x21, #1 does as well as #2: "below 2" and "at most 1" are one test.
        let at_most_one = words(&[lead[0], lead[1], 0xf100_06bf, 0xc8e0_fc41]);
        assert_eq!(aarch64::copies(&at_most_one, 0, &|_| false), [12]);
    }

    #[test]
    fn an_increment_or_a_swap_elsewhere_is_not_a_copy() {
        let swap = 0xc8e0_fc41; // casal x0, x1, [x2]
        // add x22, x21, #4 where the decrement subtracts.
        let increment = words(&[0x9100_4002, 0x9100_12b6, 0xf100_0abf, swap]);
        assert_eq!(aarch64::copies(&increment, 0, &|_| false), NONE);
        // No compare with 2: a plain exchange of the word.
        let exchange = words(&[0x9100_4002, 0xd100_12b6, 0xaa15_03e0, swap]);
        assert_eq!(aarch64::copies(&exchange, 0, &|_| false), NONE);
        // A word at offset 24, not 16.
        let elsewhere = words(&[0x9100_6002, 0xd100_12b6, 0xf100_0abf, swap]);
        assert_eq!(aarch64::copies(&elsewhere, 0, &|_| false), NONE);
        // The shape, but too far back to belong to this swap.
        let mut far = vec![0x9100_4002, 0xd100_12b6, 0xf100_0abf];
        far.extend([0xd503_201f; WINDOW]); // nop
        far.push(swap);
        assert_eq!(aarch64::copies(&words(&far), 0, &|_| false), NONE);
    }

    #[test]
    fn a_call_is_followed_to_where_it_goes() {
        // The call sits 12 bytes into code that starts at 0x1000.
        let lead = [0x9100_4002, 0xd100_12b6, 0xf100_0abf];
        let back = words(&[lead[0], lead[1], lead[2], 0x97ff_fffe]); // bl .-8
        assert_eq!(
            aarch64::copies(&back, 0x1000, &|target| target == 0x1000 + 12 - 8),
            [12]
        );
        let forward = words(&[lead[0], lead[1], lead[2], 0x9400_0400]); // bl .+0x1000
        assert_eq!(
            aarch64::copies(&forward, 0x1000, &|target| target == 0x1000 + 12 + 0x1000),
            [12]
        );
    }

    #[cfg(target_arch = "x86_64")]
    #[test]
    fn the_x86_64_builds_own_function_has_the_shape_once() {
        for (text, address) in [
            (
                include_str!("../fixtures/decrefshared-cpython-3.15.2-x86_64.hex"),
                0x180_1080,
            ),
            (
                include_str!("../fixtures/decrefshared-cpython-3.14.10-x86_64.hex"),
                0x180_2a44,
            ),
        ] {
            let code = fixture(text);
            assert_eq!(x86_64::copies(&code, address).len(), 1, "{address:#x}");
        }
    }

    #[cfg(target_arch = "x86_64")]
    #[test]
    fn an_x86_64_increment_or_a_swap_elsewhere_is_not_a_copy() {
        // mov rax,[rdi+16]; lea rcx,[rax-4]; cmp rax,2; lock cmpxchg [rdi+16],rcx; ret
        let decrement = [
            0x48, 0x8b, 0x47, 0x10, 0x48, 0x8d, 0x48, 0xfc, 0x48, 0x83, 0xf8, 0x02, 0xf0, 0x48,
            0x0f, 0xb1, 0x4f, 0x10, 0xc3,
        ];
        assert_eq!(x86_64::copies(&decrement, 0x1000), [12]);
        // lea rcx,[rax+4]: an increment.
        let mut increment = decrement;
        increment[7] = 0x04;
        assert_eq!(x86_64::copies(&increment, 0x1000), NONE);
        // lock cmpxchg [rdi+24],rcx: another word.
        let mut elsewhere = decrement;
        elsewhere[17] = 0x18;
        assert_eq!(x86_64::copies(&elsewhere, 0x1000), NONE);
        // cmp rax,7: not the queueing test.
        let mut other_test = decrement;
        other_test[11] = 0x07;
        assert_eq!(x86_64::copies(&other_test, 0x1000), NONE);
        // sub rcx,4 does as well as the lea: mov rcx,rax; sub rcx,4 is 7 bytes for 4.
        let with_sub = [
            0x48, 0x8b, 0x47, 0x10, 0x48, 0x89, 0xc1, 0x48, 0x83, 0xe9, 0x04, 0x48, 0x83, 0xf8,
            0x02, 0xf0, 0x48, 0x0f, 0xb1, 0x4f, 0x10, 0xc3,
        ];
        assert_eq!(x86_64::copies(&with_sub, 0x1000), [15]);
    }

    #[cfg(target_arch = "x86_64")]
    #[test]
    fn a_swap_through_a_pointer_to_the_shared_count_is_a_copy() {
        // GCC's way: mov rax,[rdi+16]; lea rdx,[rdi+16]; cmp rax,1; lea rcx,[rax-4];
        // lock cmpxchg [rdx],rcx.
        let decrement = [
            0x48, 0x8b, 0x47, 0x10, 0x48, 0x8d, 0x57, 0x10, 0x48, 0x83, 0xf8, 0x01, 0x48, 0x8d,
            0x48, 0xfc, 0xf0, 0x48, 0x0f, 0xb1, 0x0a,
        ];
        assert_eq!(x86_64::copies(&decrement, 0x1000), [16]);
        // lea rdx,[rdi+24]: a pointer to another word.
        let mut elsewhere = decrement;
        elsewhere[7] = 0x18;
        assert_eq!(x86_64::copies(&elsewhere, 0x1000), NONE);
        // lea rsi,[rdi+16]: a pointer the swap doesn't go through.
        let mut another = decrement;
        another[6] = 0x77;
        assert_eq!(x86_64::copies(&another, 0x1000), NONE);
    }

    #[test]
    fn bytes_that_are_not_an_object_file_are_not_read() {
        assert_eq!(scan_bytes(b"not an object file"), Err(Unread::NoFile));
    }

    #[test]
    fn a_file_that_names_only_its_exports_is_not_looked_through() {
        // The C library, with its full symbol table taken away if it came with one: every
        // section header of type SHT_SYMTAB (2) becomes SHT_NULL (0).
        let path = crate::symbols::file_of(libc::getpid as *const () as usize).unwrap();
        let mut bytes = fs::read(path).unwrap();
        let word =
            |bytes: &[u8], at: usize| usize::from(bytes[at]) | usize::from(bytes[at + 1]) << 8;
        let table = usize::try_from(u64::from_le_bytes(bytes[0x28..0x30].try_into().unwrap()));
        let (table, size, count) = (table.unwrap(), word(&bytes, 0x3a), word(&bytes, 0x3c));
        for header in (0..count).map(|index| table + index * size) {
            if bytes[header + 4..header + 8] == [2, 0, 0, 0] {
                bytes[header + 4] = 0;
            }
        }
        assert_eq!(scan_bytes(&bytes), Err(Unread::OnlyExported));
    }

    #[test]
    fn this_test_program_has_no_copy_of_the_decrement() {
        let scan = scan_file("/proc/self/exe").unwrap();
        assert!(scan.functions > 100, "{scan:?}");
        assert!(scan.copies.is_empty(), "{scan:?}");
    }
}
