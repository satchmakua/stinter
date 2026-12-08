//! aarch64: which instruction a jump displaces, and its copy in a trampoline.
//!
//! Every A64 instruction is four bytes and a direct jump (`b`) is one of them, so the
//! patch replaces exactly one instruction. `b` reaches 128 MB either way, which is why
//! the trampoline sits in a page mapped near the function: the way back into the
//! function has to be a direct jump too. Code built with branch protection takes an
//! indirect jump only at a landing pad, and a `ret` used as a jump costs a mispredicted
//! return on every call.
//!
//! A function built with branch protection starts with a landing pad (`bti c`,
//! `paciasp`). The pad stays where it is, because calls through a pointer must land on
//! it, and the patch replaces the instruction after it.
//!
//! Everything here is pure: bytes and addresses in, bytes or a [`Refusal`] out. Nothing
//! reads or writes the running process and nothing depends on the processor this is
//! compiled for, so the real entry bytes of each supported interpreter are tested as
//! fixtures on any machine.

use super::Refusal;

/// The length of every instruction, and of the `b` the patch writes.
pub const WORD: usize = 4;

/// How far a `b` reaches, forwards or backwards, in bytes: 128 MB.
pub const REACH: u64 = 1 << 27;

/// The length of the [`gate`].
pub const GATE_LEN: usize = 16;

/// `ldr x16, <8 bytes on>`.
const LDR_X16_NEXT_QUAD: u32 = 0x5800_0050;
/// `br x16`.
const BR_X16: u32 = 0xd61f_0200;

/// What a function's first instruction does for a call that reaches it through a
/// pointer, in code built with branch protection.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Pad {
    /// Not a landing pad. The patch replaces the first instruction.
    None,
    /// `bti c`, `bti j` or `bti jc`: it only marks the spot. It stays in place and the
    /// patch replaces the second instruction.
    Target,
    /// `paciasp` or `pacibsp`: it marks the spot and signs the return address, which the
    /// function checks before it returns. It stays in place too, and a fresh call into
    /// the trampoline has to run a copy of it first.
    Signing,
}

/// The displaced instruction, ready to be written into a trampoline.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Relocated {
    /// The trampoline's code: a copy of the landing pad when it is a [`Pad::Signing`]
    /// one, then the displaced instruction re-encoded for the trampoline's address,
    /// then a jump back to the instruction after it.
    pub code: Vec<u8>,
    /// Where in the function the instruction the patch replaces starts: 0, or
    /// [`WORD`] after a landing pad.
    pub at: usize,
    /// Where in [`code`](Self::code) a jump from the patched function resumes: past the
    /// copy of the landing pad, which that call has already run in place. A fresh call
    /// of the function starts at 0.
    pub resume: usize,
    /// What the function's first instruction is.
    pub pad: Pad,
}

/// Instructions being written for one address, with that address kept in step.
struct Assembler {
    start: u64,
    words: Vec<u32>,
}

impl Assembler {
    /// The address the next instruction will sit at.
    fn here(&self) -> u64 {
        self.start + (self.words.len() * WORD) as u64
    }

    fn push(&mut self, word: u32) {
        self.words.push(word);
    }

    /// `b target`.
    fn jump(&mut self, target: u64) -> Result<(), Refusal> {
        self.push(u32::from_le_bytes(jump(self.here(), target)?));
        Ok(())
    }

    /// `adrp register, <the page of target>` then `add register, register, <the rest>`.
    fn address(&mut self, register: u32, target: u64) -> Result<(), Refusal> {
        let pages = (target >> 12) as i64 - (self.here() >> 12) as i64;
        if !(-(1 << 20)..1 << 20).contains(&pages) {
            return Err(Refusal::OutOfReach);
        }
        let pages = pages as u32;
        self.push(0x9000_0000 | (pages & 3) << 29 | (pages >> 2 & 0x7_ffff) << 5 | register);
        self.push(0x9100_0000 | (target as u32 & 0xfff) << 10 | register << 5 | register);
        Ok(())
    }

    fn bytes(&self) -> Vec<u8> {
        self.words
            .iter()
            .flat_map(|word| word.to_le_bytes())
            .collect()
    }
}

/// Reads the instruction at `offset`, or `None` when the bytes stop short of it.
fn word_at(code: &[u8], offset: usize) -> Option<u32> {
    let bytes = code.get(offset..offset + WORD)?;
    Some(u32::from_le_bytes([bytes[0], bytes[1], bytes[2], bytes[3]]))
}

/// Reads a signed field of `bits` bits that starts at bit `low`.
fn field(word: u32, low: u32, bits: u32) -> i64 {
    let value = i64::from(word >> low) & ((1 << bits) - 1);
    (value << (64 - bits)) >> (64 - bits)
}

/// Where the direct branch `word`, sitting at `address`, goes; `None` when `word` isn't
/// one. `b`, `bl`, `b.cond`, `cbz`, `cbnz`, `tbz` and `tbnz` are the direct branches.
fn branch_target(word: u32, address: u64) -> Option<u64> {
    let words = if word & 0x7c00_0000 == 0x1400_0000 {
        field(word, 0, 26)
    } else if word & 0xff00_0000 == 0x5400_0000 || word & 0x7e00_0000 == 0x3400_0000 {
        field(word, 5, 19)
    } else if word & 0x7e00_0000 == 0x3600_0000 {
        field(word, 5, 14)
    } else {
        return None;
    };
    Some(address.wrapping_add_signed(words * WORD as i64))
}

fn pad_of(word: u32) -> Pad {
    match word {
        0xd503_245f | 0xd503_249f | 0xd503_24df => Pad::Target,
        0xd503_233f | 0xd503_237f => Pad::Signing,
        _ => Pad::None,
    }
}

/// Writes the copy of `word`, which sat at `address`, `offset` bytes into the function.
/// Returns whether the copy runs on into what follows it; if not, it has already jumped.
fn displace(
    word: u32,
    address: u64,
    offset: usize,
    back: u64,
    code: &mut Assembler,
) -> Result<bool, Refusal> {
    let unsupported = |what| Err(Refusal::Unsupported { offset, what });
    let register = word & 31;

    // Bits 28 to 25 name the instruction's group.
    match word >> 25 & 0xf {
        // Reserved: `udf` and nothing else that belongs in a function.
        0 if word >> 16 == 0 => return unsupported("an instruction that always faults"),
        0 | 1 | 3 => return Err(Refusal::Undecodable { offset }),
        // Branches, exceptions and system instructions.
        0b1010 | 0b1011 => {
            if word & 0xfc00_0000 == 0x9400_0000 {
                return unsupported("a call");
            }
            if let Some(target) = branch_target(word, address) {
                if word & 0xfc00_0000 == 0x1400_0000 {
                    // `b`: nothing follows it.
                    code.jump(target)?;
                    return Ok(false);
                }
                // A conditional branch reaches 1 MB at most (`tbz`: 32 KB), so it is
                // re-aimed two instructions on, at a `b` that goes the rest of the way.
                let two_on = if word & 0x7e00_0000 == 0x3600_0000 {
                    word & !(0x3fff << 5) | 2 << 5
                } else {
                    word & !(0x7_ffff << 5) | 2 << 5
                };
                code.push(two_on);
                code.jump(back)?;
                code.jump(target)?;
                return Ok(false);
            }
            if word & 0xfe00_0000 == 0xd600_0000 {
                return match word >> 21 & 0xf {
                    0 => unsupported("an indirect jump"),
                    1 => unsupported("an indirect call"),
                    2 => unsupported("a return"),
                    4 | 5 => unsupported("an exception return"),
                    _ => Err(Refusal::Undecodable { offset }),
                };
            }
            if word & 0xff00_0000 == 0xd400_0000 {
                return unsupported("a system call or a breakpoint");
            }
            if word & 0xffc0_0000 != 0xd500_0000 {
                return Err(Refusal::Undecodable { offset });
            }
            // A system instruction (`mrs`, a hint): it reads no address of its own.
        }
        // `adr` and `adrp`: the address they make must stay the one it was.
        0b1000 | 0b1001 if word & 0x1f00_0000 == 0x1000_0000 => {
            let distance = field(word, 5, 19) << 2 | i64::from(word >> 29 & 3);
            let target = if word >> 31 == 0 {
                address.wrapping_add_signed(distance)
            } else {
                (address & !0xfff).wrapping_add_signed(distance << 12)
            };
            code.address(register, target)?;
            return Ok(true);
        }
        // A load of a literal: data that sits near the function, out of reach from here.
        _ if word & 0x3b00_0000 == 0x1800_0000 => {
            let load = match (word >> 26 & 1, word >> 30) {
                (1, _) => return unsupported("a load of a literal into a vector register"),
                (_, 3) => return unsupported("a prefetch of a literal"),
                // Register 31 here is the zero register, which can't hold the address.
                _ if register == 31 => {
                    return unsupported("a load of a literal that is thrown away");
                }
                (_, 0) => 0xb940_0000, // ldr w, [x]
                (_, 1) => 0xf940_0000, // ldr x, [x]
                _ => 0xb980_0000,      // ldrsw x, [x]
            };
            let target = address.wrapping_add_signed(field(word, 5, 19) * WORD as i64);
            code.address(register, target)?;
            code.push(load | register << 5 | register);
            return Ok(true);
        }
        _ => {}
    }
    // Everything else works on registers and memory it names itself, wherever it sits.
    code.push(word);
    Ok(true)
}

/// Works out which instruction a jump at the entry displaces and re-encodes it for a
/// trampoline.
///
/// `entry` is the function's first bytes as they sit at `entry_address`; 8 bytes is
/// always enough. A branch, an `adr` or `adrp`, or a load of a literal is rewritten so
/// it still reaches the same address from `trampoline_address`.
///
/// ```
/// use stinter_tap::patch::aarch64::{Pad, relocate};
///
/// // stp x29, x30, [sp, #-64]! ; stp x24, x23, [sp, #16]
/// let entry = [0xfd, 0x7b, 0xbc, 0xa9, 0xf8, 0x5f, 0x01, 0xa9];
/// let relocated = relocate(&entry, 0x1000, 0x2000).unwrap();
/// assert_eq!((relocated.at, relocated.pad), (0, Pad::None));
/// assert_eq!(relocated.code[..4], entry[..4]); // the stp, unchanged
/// assert_eq!(relocated.code[4..], [0x00, 0xfc, 0xff, 0x17]); // then: b 0x1004
/// ```
///
/// # Errors
///
/// A [`Refusal`] when the entry is too short or isn't an instruction, when the
/// instruction can't be moved (a return, a call, an indirect jump, a breakpoint), or when
/// the trampoline is too far away for a jump back or for the address the instruction
/// names.
pub fn relocate(
    entry: &[u8],
    entry_address: u64,
    trampoline_address: u64,
) -> Result<Relocated, Refusal> {
    let first = word_at(entry, 0).ok_or(Refusal::TooShort { have: 0 })?;
    let pad = pad_of(first);
    let at = if pad == Pad::None { 0 } else { WORD };
    let displaced = word_at(entry, at).ok_or(Refusal::TooShort { have: at })?;

    let mut code = Assembler {
        start: trampoline_address,
        words: Vec::new(),
    };
    if pad == Pad::Signing {
        code.push(first);
    }
    let resume = code.words.len() * WORD;
    let address = entry_address + at as u64;
    let back = address + WORD as u64;
    if displace(displaced, address, at, back, &mut code)? {
        code.jump(back)?;
    }
    Ok(Relocated {
        code: code.bytes(),
        at,
        resume,
        pad,
    })
}

/// Encodes `b to` for an instruction that sits at `from`: the jump the patch writes over
/// the function, and the one that leads back into it.
///
/// # Errors
///
/// [`Refusal::OutOfReach`] when `to` is [`REACH`] or more away, or either address isn't a
/// multiple of four.
pub fn jump(from: u64, to: u64) -> Result<[u8; WORD], Refusal> {
    let distance = to.wrapping_sub(from) as i64;
    let reach = REACH as i64;
    if !(-reach..reach).contains(&distance)
        || distance % WORD as i64 != 0
        || !from.is_multiple_of(4)
    {
        return Err(Refusal::OutOfReach);
    }
    let words = (distance / WORD as i64) as u32 & 0x03ff_ffff;
    Ok((0x1400_0000 | words).to_le_bytes())
}

/// The gate: `ldr x16, <8 bytes on>`, `br x16`, then the hook's address.
///
/// The hook lives in the tap's own library, usually out of a `b`'s reach, so the patch
/// jumps here and the gate goes the rest of the way. `x16` is free for this: the
/// procedure call standard lets code that sits between a call and its function use it.
#[must_use]
pub fn gate(hook: u64) -> [u8; GATE_LEN] {
    let mut gate = [0; GATE_LEN];
    gate[..4].copy_from_slice(&LDR_X16_NEXT_QUAD.to_le_bytes());
    gate[4..8].copy_from_slice(&BR_X16.to_le_bytes());
    gate[8..].copy_from_slice(&hook.to_le_bytes());
    gate
}

/// Checks that nothing in the function jumps back to the instruction the patch replaces.
///
/// `body` is the whole function and `at` is [`Relocated::at`]. A jump to the function's
/// first instruction is a call of the function by another name, and may reach the patch.
/// A jump to a patched second instruction is a loop inside the function, which would
/// enter the hook again from the middle of a call, so it is refused.
///
/// This sees the function's own body only. Words in it that aren't branches, data
/// included, are passed over: with fixed-width instructions they can't hide one.
///
/// # Errors
///
/// [`Refusal::BranchIntoPatch`] for such a jump.
pub fn check_body(body: &[u8], at: usize) -> Result<(), Refusal> {
    if at == 0 {
        return Ok(());
    }
    for from in (0..body.len()).step_by(WORD) {
        let Some(word) = word_at(body, from) else {
            break;
        };
        if from != at && branch_target(word, from as u64) == Some(at as u64) {
            return Err(Refusal::BranchIntoPatch { from, to: at });
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    const CPYTHON_3_15_2: &str =
        include_str!("../../fixtures/decrefshared-cpython-3.15.2-aarch64.hex");
    const CPYTHON_3_14_10: &str =
        include_str!("../../fixtures/decrefshared-cpython-3.14.10-aarch64.hex");
    const BUILDS: [(&str, u64); 2] = [(CPYTHON_3_15_2, 0x79_85dc), (CPYTHON_3_14_10, 0x75_c08c)];

    // Encodings as `aarch64-linux-gnu-as` (binutils 2.46) wrote them.
    const STP_FRAME: u32 = 0xa9bc_7bfd; // stp x29, x30, [sp, #-64]!
    const BTI_C: u32 = 0xd503_245f;
    const BTI_J: u32 = 0xd503_249f;
    const BTI_JC: u32 = 0xd503_24df;
    const BTI: u32 = 0xd503_241f;
    const PACIASP: u32 = 0xd503_233f;
    const PACIBSP: u32 = 0xd503_237f;
    const PACIAZ: u32 = 0xd503_231f;
    const NOP: u32 = 0xd503_201f;
    const MRS_TPIDR: u32 = 0xd53b_d049; // mrs x9, tpidr_el0

    /// Reads a fixture: hex bytes separated by whitespace, `#` lines are comments.
    fn fixture(text: &str) -> Vec<u8> {
        text.lines()
            .filter(|line| !line.starts_with('#'))
            .flat_map(str::split_whitespace)
            .map(|byte| u8::from_str_radix(byte, 16).expect("fixture bytes are hex"))
            .collect()
    }

    fn bytes(words: &[u32]) -> Vec<u8> {
        words.iter().flat_map(|word| word.to_le_bytes()).collect()
    }

    fn words(code: &[u8]) -> Vec<u32> {
        (0..code.len())
            .step_by(WORD)
            .map(|offset| word_at(code, offset).expect("whole instructions"))
            .collect()
    }

    /// `b to` from `from`, as a word.
    fn b(from: u64, to: u64) -> u32 {
        u32::from_le_bytes(jump(from, to).unwrap())
    }

    #[test]
    fn fixtures_hold_the_whole_function() {
        for (text, _) in BUILDS {
            assert_eq!(fixture(text).len(), 468);
        }
    }

    #[test]
    fn real_entries_displace_the_frame_push() {
        for (text, address) in BUILDS {
            let body = fixture(text);
            let trampoline = address - 0x10_0000;
            let relocated = relocate(&body[..8], address, trampoline).unwrap();
            assert_eq!((relocated.at, relocated.resume), (0, 0));
            assert_eq!(relocated.pad, Pad::None);
            // stp x29, x30, [sp, #-64]! moves unchanged, then b entry+4.
            assert_eq!(
                words(&relocated.code),
                [STP_FRAME, b(trampoline + 4, address + 4)]
            );
            assert_eq!(check_body(&body, relocated.at), Ok(()));
        }
    }

    #[test]
    fn real_bodies_never_jump_to_their_second_instruction() {
        for (text, _) in BUILDS {
            assert_eq!(check_body(&fixture(text), WORD), Ok(()));
        }
    }

    #[test]
    fn a_jump_reaches_128_megabytes_and_no_further() {
        assert_eq!(jump(0, 0x4000), Ok(0x1400_1000_u32.to_le_bytes()));
        assert_eq!(jump(4, 0xf_f000), Ok(0x1403_fbff_u32.to_le_bytes()));
        assert_eq!(
            jump(0x1000, 0x1000 - 0x80),
            Ok(0x17ff_ffe0_u32.to_le_bytes())
        );
        assert!(jump(0, REACH - 4).is_ok());
        assert!(jump(REACH, 0).is_ok());
        assert_eq!(jump(0, REACH), Err(Refusal::OutOfReach));
        assert_eq!(jump(REACH + 4, 0), Err(Refusal::OutOfReach));
        assert_eq!(jump(0, 0x4002), Err(Refusal::OutOfReach));
        assert_eq!(jump(2, 0x4002), Err(Refusal::OutOfReach));
    }

    #[test]
    fn the_gate_loads_the_hook_and_jumps_to_it() {
        let gate = gate(0x7f12_3456_789c);
        assert_eq!(words(&gate[..8]), [0x5800_0050, 0xd61f_0200]);
        assert_eq!(gate[8..], 0x7f12_3456_789c_u64.to_le_bytes());
    }

    #[test]
    fn a_landing_pad_stays_and_the_next_instruction_moves() {
        for pad in [BTI_C, BTI_J, BTI_JC] {
            let relocated = relocate(&bytes(&[pad, STP_FRAME]), 0x1000, 0x9000).unwrap();
            assert_eq!((relocated.at, relocated.resume), (WORD, 0));
            assert_eq!(relocated.pad, Pad::Target);
            assert_eq!(words(&relocated.code), [STP_FRAME, b(0x9004, 0x1008)]);
        }
    }

    #[test]
    fn a_signing_pad_is_copied_for_fresh_calls_and_skipped_on_the_way_through() {
        for pad in [PACIASP, PACIBSP] {
            let relocated = relocate(&bytes(&[pad, STP_FRAME]), 0x1000, 0x9000).unwrap();
            assert_eq!((relocated.at, relocated.resume), (WORD, WORD));
            assert_eq!(relocated.pad, Pad::Signing);
            assert_eq!(words(&relocated.code), [pad, STP_FRAME, b(0x9008, 0x1008)]);
        }
    }

    #[test]
    fn hints_that_are_not_landing_pads_move_like_anything_else() {
        // `bti` with no target accepts no branch, and `paciaz` isn't a landing pad.
        for hint in [BTI, PACIAZ, NOP, MRS_TPIDR] {
            let relocated = relocate(&bytes(&[hint, STP_FRAME]), 0x1000, 0x9000).unwrap();
            assert_eq!((relocated.at, relocated.pad), (0, Pad::None));
            assert_eq!(words(&relocated.code), [hint, b(0x9004, 0x1004)]);
        }
    }

    #[test]
    fn a_displaced_jump_keeps_its_target_and_needs_no_way_back() {
        // b .+0x4000
        let relocated = relocate(&bytes(&[0x1400_1000]), 0x10_0000, 0x20_0000).unwrap();
        assert_eq!(words(&relocated.code), [b(0x20_0000, 0x10_4000)]);
    }

    #[test]
    fn a_displaced_conditional_branch_goes_through_a_jump() {
        let cases = [
            (0x5400_03a0, 0x74, 0x5400_0040), // b.eq .+0x74 (3.15.2's, at +0x40 there)
            (0x3500_0a37, 0x144, 0x3500_0057), // cbnz w23, .+0x144 (3.15.2's, at +0x74)
            (0xb400_0043, 0x8, 0xb400_0043),  // cbz x3, .+8
            (0x3670_0056, 0x8, 0x3670_0056),  // tbz w22, #14, .+8
            (0xb7ff_fe09, -0x40, 0xb7f8_0049), // tbnz x9, #63, .-0x40
        ];
        for (word, distance, two_on) in cases {
            let (address, trampoline) = (0x40_0000_u64, 0x30_0000_u64);
            let relocated = relocate(&bytes(&[word]), address, trampoline).unwrap();
            assert_eq!(
                words(&relocated.code),
                [
                    two_on,
                    b(trampoline + 4, address + 4),
                    b(trampoline + 8, address.wrapping_add_signed(distance)),
                ],
                "{word:#x}"
            );
        }
    }

    #[test]
    fn a_displaced_adr_or_adrp_still_makes_the_same_address() {
        // adr x5, .+0x1234 at 0x40_0024 names 0x40_1258. From 0x7ff_e000 that is
        // adrp x5, <page 0x40_1000> ; add x5, x5, #0x258.
        let relocated = relocate(&bytes(&[0x1000_91a5]), 0x40_0024, 0x7ff_e000).unwrap();
        assert_eq!(
            words(&relocated.code),
            [0xf0fc_2005, 0x9109_60a5, b(0x7ff_e008, 0x40_0028)]
        );
        // adrp x21, <page 0x142_a000> at 0x79_86b0 (3.15.2's, at +0xd4 there).
        let relocated = relocate(&bytes(&[0xd000_6495]), 0x79_86b0, 0x69_0000).unwrap();
        assert_eq!(
            words(&relocated.code),
            [0xd000_6cd5, 0x9100_02b5, b(0x69_0008, 0x79_86b4)]
        );
    }

    #[test]
    fn a_displaced_literal_load_reads_the_same_word() {
        let (address, trampoline) = (0x40_002c_u64, 0x30_0000_u64);
        let cases = [
            (0x5800_2008, 0xf940_0108), // ldr x8, .+0x400 -> ldr x8, [x8]
            (0x1800_2008, 0xb940_0108), // ldr w8, .+0x400 -> ldr w8, [x8]
            (0x9800_2008, 0xb980_0108), // ldrsw x8, .+0x400 -> ldrsw x8, [x8]
        ];
        for (word, load) in cases {
            let relocated = relocate(&bytes(&[word]), address, trampoline).unwrap();
            // The literal is at 0x40_042c: adrp x8, <page 0x40_0000> ; add x8, x8, #0x42c.
            assert_eq!(
                words(&relocated.code),
                [
                    0x9000_0808,
                    0x9110_b108,
                    load,
                    b(trampoline + 12, address + 4)
                ],
                "{word:#x}"
            );
        }
    }

    #[test]
    fn instructions_that_cannot_move_are_refused() {
        let cases = [
            (0x9400_0ffe, "a call"),                                     // bl
            (0xd65f_03c0, "a return"),                                   // ret
            (0xd65f_0bff, "a return"),                                   // retaa
            (0xd61f_0200, "an indirect jump"),                           // br x16
            (0xd63f_0100, "an indirect call"),                           // blr x8
            (0xd69f_03e0, "an exception return"),                        // eret
            (0xd400_0001, "a system call or a breakpoint"),              // svc #0
            (0xd420_0020, "a system call or a breakpoint"),              // brk #1
            (0xd440_0000, "a system call or a breakpoint"),              // hlt #0
            (0x0000_0007, "an instruction that always faults"),          // udf #7
            (0x9c00_2001, "a load of a literal into a vector register"), // ldr q1, .+0x400
            (0xd800_2000, "a prefetch of a literal"),                    // prfm pldl1keep, .+0x400
            (0x5800_201f, "a load of a literal that is thrown away"),    // ldr xzr, .+0x400
        ];
        for (word, what) in cases {
            assert_eq!(
                relocate(&bytes(&[word]), 0x1000, 0x9000),
                Err(Refusal::Unsupported { offset: 0, what }),
                "{what}"
            );
        }
        // The same after a landing pad: bti c ; ret.
        assert_eq!(
            relocate(&bytes(&[BTI_C, 0xd65f_03c0]), 0x1000, 0x9000),
            Err(Refusal::Unsupported {
                offset: WORD,
                what: "a return"
            })
        );
    }

    #[test]
    fn words_that_are_not_instructions_are_refused() {
        // Reserved groups, and two holes in the branch group.
        for word in [
            0x0001_0000,
            0x0200_0000,
            0x0600_0000,
            0x5500_0000,
            0xd700_0000,
        ] {
            assert_eq!(
                relocate(&bytes(&[word]), 0x1000, 0x9000),
                Err(Refusal::Undecodable { offset: 0 }),
                "{word:#x}"
            );
        }
    }

    #[test]
    fn too_few_bytes_are_refused() {
        assert_eq!(
            relocate(&[0xfd, 0x7b, 0xbc], 0x1000, 0x9000),
            Err(Refusal::TooShort { have: 0 })
        );
        assert_eq!(
            relocate(&bytes(&[PACIASP]), 0x1000, 0x9000),
            Err(Refusal::TooShort { have: WORD })
        );
    }

    #[test]
    fn a_trampoline_out_of_reach_is_refused() {
        let far = 0x1000 + REACH + 0x1000;
        assert_eq!(
            relocate(&bytes(&[STP_FRAME]), 0x1000, far),
            Err(Refusal::OutOfReach)
        );
        // A target the trampoline can't reach, though the function is near: b .+0x7fff000.
        assert_eq!(
            relocate(&bytes(&[0x15ff_fc00]), 0x800_0000, 0x10_0000),
            Err(Refusal::OutOfReach)
        );
    }

    #[test]
    fn a_loop_back_to_a_patched_second_instruction_is_refused() {
        // bti c ; stp ; nop ; b.ne -8 (to the stp) ; ret
        let looping = bytes(&[BTI_C, STP_FRAME, NOP, 0x54ff_ffc1, 0xd65f_03c0]);
        assert_eq!(
            check_body(&looping, WORD),
            Err(Refusal::BranchIntoPatch { from: 12, to: WORD })
        );
        // The same loop is no trouble when the patch is on the first instruction, and
        // a jump to the first instruction is a call by another name.
        assert_eq!(check_body(&looping, 0), Ok(()));
        let recursing = bytes(&[BTI_C, STP_FRAME, NOP, 0x17ff_fffd, 0xd65f_03c0]);
        assert_eq!(check_body(&recursing, WORD), Ok(()));
    }
}
