//! x86-64: which instructions a 5-byte jump displaces, and their copy in a trampoline.
//!
//! Everything here is pure: bytes and addresses in, bytes or a [`Refusal`] out. Nothing
//! reads or writes the running process, so the real entry bytes of each supported
//! interpreter are tested as fixtures.

use iced_x86::{
    BlockEncoder, BlockEncoderOptions, Code, Decoder, DecoderOptions, FlowControl, Instruction,
    InstructionBlock, OpKind,
};

use super::Refusal;

/// The length of `jmp rel32`, the jump the patch writes over the function's entry.
pub const JUMP_LEN: usize = 5;

/// The displaced instructions, ready to be written into a trampoline.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Relocated {
    /// The displaced instructions re-encoded for the trampoline's address, followed by
    /// a jump back to the first instruction the patch leaves in place.
    pub code: Vec<u8>,
    /// How many bytes of the function the patch replaces: whole instructions, at least
    /// [`JUMP_LEN`]. The bytes past the jump are padding nothing may land on.
    pub displaced: usize,
}

/// Decodes whole instructions from the entry until a jump fits over them.
fn decode_displaced(entry: &[u8], entry_address: u64) -> Result<Vec<Instruction>, Refusal> {
    let mut decoder = Decoder::with_ip(64, entry, entry_address, DecoderOptions::NONE);
    let mut instructions = Vec::new();
    while decoder.position() < JUMP_LEN {
        let offset = decoder.position();
        if !decoder.can_decode() {
            return Err(Refusal::TooShort { have: offset });
        }
        let instruction = decoder.decode();
        if instruction.is_invalid() {
            return Err(Refusal::Undecodable { offset });
        }
        let unsupported = |what| Err(Refusal::Unsupported { offset, what });
        match instruction.flow_control() {
            FlowControl::Next | FlowControl::ConditionalBranch => {}
            // Whatever follows an unconditional jump may not be code, so it can only be
            // the last instruction displaced.
            FlowControl::UnconditionalBranch if decoder.position() >= JUMP_LEN => {}
            FlowControl::UnconditionalBranch => return unsupported("a jump with no room after it"),
            FlowControl::Return => return unsupported("a return"),
            FlowControl::IndirectBranch => return unsupported("an indirect jump"),
            FlowControl::Call => return unsupported("a call"),
            FlowControl::IndirectCall => return unsupported("an indirect call"),
            FlowControl::Interrupt => return unsupported("an interrupt or a breakpoint"),
            FlowControl::XbeginXabortXend => return unsupported("a transaction instruction"),
            FlowControl::Exception => return unsupported("an instruction that always faults"),
        }
        instructions.push(instruction);
    }
    Ok(instructions)
}

/// Works out what a jump over the entry displaces and re-encodes it for a trampoline.
///
/// `entry` is the function's first bytes as they sit at `entry_address`; 16 bytes is
/// always enough. Branches and instruction-pointer-relative operands among the displaced
/// instructions are re-targeted so they still reach the same addresses from
/// `trampoline_address`.
///
/// ```
/// use stinter_tap::patch::x86_64::relocate;
///
/// // mov rax, [rdi+0x10] ; lea rcx, [rax-4] ; cmp rax, 2
/// let entry = [0x48, 0x8b, 0x47, 0x10, 0x48, 0x8d, 0x48, 0xfc, 0x48, 0x83, 0xf8, 0x02];
/// let relocated = relocate(&entry, 0x1000, 0x2000).unwrap();
/// assert_eq!(relocated.displaced, 8); // two whole instructions cover the 5-byte jump
/// assert_eq!(relocated.code[..8], entry[..8]);
/// assert_eq!(relocated.code[8], 0xe9); // then: jmp 0x1008
/// ```
///
/// # Errors
///
/// A [`Refusal`] when the entry is too short or undecodable, when it holds an instruction
/// that can't be moved (a return, a call, an indirect jump, a breakpoint), or when the
/// trampoline is too far away for a 32-bit jump or operand.
pub fn relocate(
    entry: &[u8],
    entry_address: u64,
    trampoline_address: u64,
) -> Result<Relocated, Refusal> {
    let mut instructions = decode_displaced(entry, entry_address)?;
    let displaced: usize = instructions.iter().map(Instruction::len).sum();
    let resume = entry_address + displaced as u64;
    let back =
        Instruction::with_branch(Code::Jmp_rel32_64, resume).map_err(|_| Refusal::OutOfReach)?;
    instructions.push(back);
    // DONT_FIX_BRANCHES: a target out of reach is an error here, not a silent rewrite
    // into a longer sequence that would need a scratch register or a memory slot.
    let block = InstructionBlock::new(&instructions, trampoline_address);
    let encoded = BlockEncoder::encode(64, block, BlockEncoderOptions::DONT_FIX_BRANCHES)
        .map_err(|_| Refusal::OutOfReach)?;
    Ok(Relocated {
        code: encoded.code_buffer,
        displaced,
    })
}

/// Checks that nothing in the function jumps back into the bytes the patch replaces.
///
/// `body` is the whole function as it sits at `address`, and `displaced` is
/// [`Relocated::displaced`]. A jump to the entry itself is fine: it reaches the patch's
/// jump. A jump to any other replaced byte would land inside that jump, so it is refused.
///
/// This sees the function's own body only. Parts the compiler moved elsewhere (a `.cold`
/// section) aren't in it.
///
/// # Errors
///
/// [`Refusal::BranchIntoPatch`] for such a jump, or [`Refusal::Undecodable`] if the body
/// can't be decoded from start to end, since then nothing can be vouched for.
pub fn check_body(body: &[u8], address: u64, displaced: usize) -> Result<(), Refusal> {
    let mut decoder = Decoder::with_ip(64, body, address, DecoderOptions::NONE);
    while decoder.can_decode() {
        let from = decoder.position();
        let instruction = decoder.decode();
        if instruction.is_invalid() {
            return Err(Refusal::Undecodable { offset: from });
        }
        if instruction.op_count() == 0 || instruction.op0_kind() != OpKind::NearBranch64 {
            continue;
        }
        let to = instruction.near_branch_target().wrapping_sub(address);
        if to > 0 && to < displaced as u64 {
            return Err(Refusal::BranchIntoPatch {
                from,
                to: to as usize,
            });
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use std::ptr;

    use super::*;

    const CPYTHON_3_15_2: &str =
        include_str!("../../fixtures/decrefshared-cpython-3.15.2-x86_64.hex");
    const CPYTHON_3_14_10: &str =
        include_str!("../../fixtures/decrefshared-cpython-3.14.10-x86_64.hex");
    const BUILDS: [(&str, u64); 2] = [(CPYTHON_3_15_2, 0x180_1080), (CPYTHON_3_14_10, 0x180_2a44)];

    /// Reads a fixture: hex bytes separated by whitespace, `#` lines are comments.
    fn fixture(text: &str) -> Vec<u8> {
        text.lines()
            .filter(|line| !line.starts_with('#'))
            .flat_map(str::split_whitespace)
            .map(|byte| u8::from_str_radix(byte, 16).expect("fixture bytes are hex"))
            .collect()
    }

    fn decode_all(code: &[u8], address: u64) -> Vec<Instruction> {
        Decoder::with_ip(64, code, address, DecoderOptions::NONE)
            .into_iter()
            .collect()
    }

    #[test]
    fn fixtures_hold_the_whole_function() {
        for (text, _) in BUILDS {
            assert_eq!(fixture(text).len(), 201);
        }
    }

    #[test]
    fn real_entries_displace_mov_and_lea() {
        for (text, address) in BUILDS {
            let body = fixture(text);
            let trampoline = address - 0x10_0000;
            let relocated = relocate(&body[..16], address, trampoline).unwrap();
            assert_eq!(relocated.displaced, 8);
            // mov rax, [rdi+0x10] ; lea rcx, [rax-4] move unchanged, then jmp entry+8.
            assert_eq!(relocated.code[..8], body[..8]);
            let instructions = decode_all(&relocated.code, trampoline);
            assert_eq!(instructions.len(), 3);
            assert_eq!(instructions[2].code(), Code::Jmp_rel32_64);
            assert_eq!(instructions[2].near_branch_target(), address + 8);
        }
    }

    #[test]
    fn the_entry_gcc_writes_displaces_mov_and_lea() {
        // The first 20 bytes in pypa's manylinux builds of 3.14.10 and 3.15.2, as
        // `stinter doctor` printed them: mov rax,[rdi+16]; lea rdx,[rdi+16]; mov r8,rax;
        // cmp rax,1; jbe; and the start of a lea.
        let entry = [
            0x48, 0x8b, 0x47, 0x10, 0x48, 0x8d, 0x57, 0x10, 0x49, 0x89, 0xc0, 0x48, 0x83, 0xf8,
            0x01, 0x76, 0x1f, 0x48, 0x8d, 0x48,
        ];
        let address = 0x50_0000;
        let trampoline = address - 0x10_0000;
        let relocated = relocate(&entry[..16], address, trampoline).unwrap();
        assert_eq!(relocated.displaced, 8);
        assert_eq!(relocated.code[..8], entry[..8]);
        let instructions = decode_all(&relocated.code, trampoline);
        assert_eq!(instructions.len(), 3);
        assert_eq!(instructions[2].near_branch_target(), address + 8);
    }

    #[test]
    fn real_bodies_never_jump_into_the_patch() {
        for (text, address) in BUILDS {
            assert_eq!(check_body(&fixture(text), address, 8), Ok(()));
        }
    }

    #[test]
    fn a_displaced_conditional_jump_keeps_its_target() {
        // The real jb to .cold from 3.15.2 (at +15 there), placed first, then nops.
        let entry = [0x0f, 0x82, 0x2b, 0xd6, 0x38, 0x00, 0x90, 0x90];
        let address = 0x180_108f;
        let target = decode_all(&entry, address)[0].near_branch_target();
        let trampoline = address + 0x2000;
        let relocated = relocate(&entry, address, trampoline).unwrap();
        assert_eq!(relocated.displaced, 6);
        let instructions = decode_all(&relocated.code, trampoline);
        assert_eq!(instructions[0].code(), Code::Jb_rel32_64);
        assert_eq!(instructions[0].near_branch_target(), target);
        assert_eq!(instructions[1].near_branch_target(), address + 6);
    }

    #[test]
    fn a_displaced_rip_relative_operand_keeps_its_address() {
        // mov rax, [rip-0x32b41a], from 3.15.2 at +0x7b: it reads _PyRuntime+0x2998.
        let entry = [0x48, 0x8b, 0x05, 0xe6, 0x4b, 0xcd, 0xff, 0x90];
        let address = 0x180_10fb;
        let operand = decode_all(&entry, address)[0].ip_rel_memory_address();
        assert_eq!(operand, 0x14d_5ce8);
        let trampoline = address - 0x4000;
        let relocated = relocate(&entry, address, trampoline).unwrap();
        assert_eq!(relocated.displaced, 7);
        assert_eq!(
            decode_all(&relocated.code, trampoline)[0].ip_rel_memory_address(),
            operand
        );
    }

    #[test]
    fn instructions_that_cannot_move_are_refused() {
        let cases: [(&[u8], &str); 6] = [
            (&[0xc3], "a return"),
            (&[0xff, 0xe0], "an indirect jump"),
            (&[0xe8, 0, 0, 0, 0], "a call"),
            (&[0xff, 0xd0], "an indirect call"),
            (&[0xcc], "an interrupt or a breakpoint"),
            (
                &[0xeb, 0x10, 0x90, 0x90, 0x90, 0x90],
                "a jump with no room after it",
            ),
        ];
        for (entry, what) in cases {
            assert_eq!(
                relocate(entry, 0x1000, 0x2000),
                Err(Refusal::Unsupported { offset: 0, what }),
                "{what}"
            );
        }
        // The same after an instruction that can move: push rbp ; ret.
        assert_eq!(
            relocate(&[0x55, 0xc3], 0x1000, 0x2000),
            Err(Refusal::Unsupported {
                offset: 1,
                what: "a return"
            })
        );
    }

    #[test]
    fn a_whole_jump_at_the_entry_can_move() {
        // jmp rel32, as another tool's patch would leave: it is chained, not refused.
        let relocated = relocate(&[0xe9, 0x00, 0x10, 0x00, 0x00], 0x1000, 0x3000).unwrap();
        assert_eq!(relocated.displaced, 5);
        assert_eq!(
            decode_all(&relocated.code, 0x3000)[0].near_branch_target(),
            0x2005
        );
    }

    #[test]
    fn too_few_bytes_are_refused() {
        assert_eq!(
            relocate(&[], 0x1000, 0x2000),
            Err(Refusal::TooShort { have: 0 })
        );
        // One whole 4-byte instruction, then nothing.
        assert_eq!(
            relocate(&[0x48, 0x8b, 0x47, 0x10], 0x1000, 0x2000),
            Err(Refusal::TooShort { have: 4 })
        );
        // An instruction cut off in the middle.
        assert_eq!(
            relocate(&[0x48, 0x8b, 0x47, 0x10, 0x48, 0x8d], 0x1000, 0x2000),
            Err(Refusal::Undecodable { offset: 4 })
        );
    }

    #[test]
    fn a_trampoline_out_of_reach_is_refused() {
        let body = fixture(CPYTHON_3_15_2);
        let far = 0x180_1080 + (1 << 33);
        assert_eq!(
            relocate(&body[..16], 0x180_1080, far),
            Err(Refusal::OutOfReach)
        );
    }

    #[test]
    fn a_jump_back_into_the_patch_is_refused() {
        // mov rax, [rdi+0x10] ; lea rcx, [rax-4] ; nop ; jmp short to +4 ; ret
        let body = [
            0x48, 0x8b, 0x47, 0x10, 0x48, 0x8d, 0x48, 0xfc, 0x90, 0xeb, 0xf9, 0xc3,
        ];
        assert_eq!(
            check_body(&body, 0x1000, 8),
            Err(Refusal::BranchIntoPatch { from: 9, to: 4 })
        );
        // A jump to the entry itself lands on the patch's jump, which is fine.
        let body = [
            0x48, 0x8b, 0x47, 0x10, 0x48, 0x8d, 0x48, 0xfc, 0x90, 0xeb, 0xf5, 0xc3,
        ];
        assert_eq!(check_body(&body, 0x1000, 8), Ok(()));
    }

    /// A page of memory to assemble a test function in. Writable first, then executable,
    /// never both.
    struct Page {
        start: *mut u8,
        len: usize,
    }

    impl Page {
        fn new() -> Self {
            let len = 4096;
            // SAFETY: an anonymous private mapping with no address hint touches nothing
            // that exists; the result is checked against MAP_FAILED.
            let start = unsafe {
                libc::mmap(
                    ptr::null_mut(),
                    len,
                    libc::PROT_READ | libc::PROT_WRITE,
                    libc::MAP_PRIVATE | libc::MAP_ANONYMOUS,
                    -1,
                    0,
                )
            };
            assert_ne!(start, libc::MAP_FAILED);
            Self {
                start: start.cast(),
                len,
            }
        }

        fn address(&self, offset: usize) -> u64 {
            self.start as u64 + offset as u64
        }

        fn write(&self, offset: usize, code: &[u8]) {
            assert!(offset + code.len() <= self.len);
            // SAFETY: the range is inside the mapping (asserted above), the mapping is
            // still writable, and `code` can't overlap memory mapped a moment ago.
            unsafe { ptr::copy_nonoverlapping(code.as_ptr(), self.start.add(offset), code.len()) };
        }

        fn make_executable(&self) {
            // SAFETY: the range is exactly the mapping this struct owns.
            let result = unsafe {
                libc::mprotect(
                    self.start.cast(),
                    self.len,
                    libc::PROT_READ | libc::PROT_EXEC,
                )
            };
            assert_eq!(result, 0);
        }

        /// Calls the code at `offset` as a function of one pointer that returns a word.
        ///
        /// # Safety
        ///
        /// The code there must be a complete function with that signature.
        unsafe fn call(&self, offset: usize, argument: *const u64) -> u64 {
            // SAFETY: the caller promises a function with this signature starts there.
            let function: extern "C" fn(*const u64) -> u64 =
                unsafe { std::mem::transmute(self.start.add(offset)) };
            function(argument)
        }
    }

    impl Drop for Page {
        fn drop(&mut self) {
            // SAFETY: the mapping is this struct's own and nothing else refers to it.
            unsafe { libc::munmap(self.start.cast(), self.len) };
        }
    }

    #[test]
    fn the_trampoline_behaves_like_the_original() {
        // The stand-in for the rest of the function: hand back what the displaced
        // instructions computed, both registers folded into the return value.
        // lea rax, [rax + rcx*2] ; ret
        const REST: [u8; 5] = [0x48, 0x8d, 0x04, 0x48, 0xc3];
        const TRAMPOLINE: usize = 256;

        for (text, _) in BUILDS {
            let body = fixture(text);
            let page = Page::new();
            // The "function": the real first 8 bytes, then the stand-in for the rest.
            page.write(0, &body[..8]);
            page.write(8, &REST);
            let relocated =
                relocate(&body[..16], page.address(0), page.address(TRAMPOLINE)).unwrap();
            page.write(TRAMPOLINE, &relocated.code);
            page.make_executable();

            // A simulated object header: the shared count is the third word (offset 16).
            for shared in [0, 1, 2, 3, 4, 8, 0x1234_5678, u64::MAX] {
                let object = [0xaaaa, 0xbbbb, shared, 0xdddd];
                // SAFETY: both offsets hold complete functions of one pointer argument:
                // the original starts at 0 and returns through REST; the trampoline's
                // copy jumps back to offset 8 and returns the same way.
                let (original, moved) = unsafe {
                    (
                        page.call(0, object.as_ptr()),
                        page.call(TRAMPOLINE, object.as_ptr()),
                    )
                };
                let expected = shared.wrapping_add(shared.wrapping_sub(4).wrapping_mul(2));
                assert_eq!(original, expected);
                assert_eq!(moved, original);
            }
        }
    }
}
