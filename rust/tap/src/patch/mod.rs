//! Patching the entry of an interpreter function so calls reach the tap first.
//!
//! The patch overwrites the function's first bytes with a jump. The instructions
//! those bytes held are *displaced*: re-encoded in a trampoline that ends with a jump
//! back into the function, so the original still runs in full (DESIGN.md §4.2).
//!
//! Refusal over risk (DESIGN.md §6.7): anything this module doesn't recognise is a
//! [`Refusal`], never a guess. A refused patch leaves the program running unprofiled.

use std::fmt;

pub mod aarch64;
#[cfg(any(target_arch = "x86_64", target_arch = "aarch64"))]
pub mod install;
#[cfg(target_arch = "x86_64")]
pub mod x86_64;

/// Why a function's entry can't be patched.
///
/// Offsets count bytes from the function's first byte.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Refusal {
    /// The bytes at `offset` aren't an instruction the decoder knows.
    Undecodable {
        /// Where decoding stopped.
        offset: usize,
    },
    /// The instruction at `offset` can't be moved: `what` names it in plain words.
    Unsupported {
        /// Where the instruction starts.
        offset: usize,
        /// What kind of instruction it is, for example `a return`.
        what: &'static str,
    },
    /// Fewer bytes were given than a jump needs.
    TooShort {
        /// How many bytes of whole instructions were available.
        have: usize,
    },
    /// The function jumps back into the bytes the patch would overwrite.
    BranchIntoPatch {
        /// Where the jumping instruction starts.
        from: usize,
        /// Where it lands, inside the patch.
        to: usize,
    },
    /// The trampoline is too far from the function for a direct jump, or for an address
    /// a displaced instruction names.
    OutOfReach,
    /// The function isn't in memory mapped read-and-execute, so it isn't ordinary code.
    NotCode,
    /// No free page could be mapped within a direct jump's reach of the function.
    NoRoomNearby,
    /// The system refused to change the protection of a page of code: the function's,
    /// or the nearby page the patch jumps to.
    Protect {
        /// The `errno` from `mprotect`.
        errno: i32,
    },
}

impl fmt::Display for Refusal {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Undecodable { offset } => {
                write!(
                    f,
                    "the bytes at +{offset} aren't an instruction I can decode"
                )
            }
            Self::Unsupported { offset, what } => {
                write!(
                    f,
                    "the instruction at +{offset} is {what}, which can't be moved"
                )
            }
            Self::TooShort { have } => {
                write!(
                    f,
                    "only {have} bytes of instructions to work with; a jump needs more"
                )
            }
            Self::BranchIntoPatch { from, to } => write!(
                f,
                "the instruction at +{from} jumps to +{to}, inside the bytes the patch replaces"
            ),
            Self::OutOfReach => {
                write!(
                    f,
                    "the trampoline is out of a direct jump's reach of the function"
                )
            }
            Self::NotCode => {
                write!(
                    f,
                    "the function isn't in memory that is read-and-execute and nothing else"
                )
            }
            Self::NoRoomNearby => write!(
                f,
                "no free page within a direct jump's reach of the function"
            ),
            Self::Protect { errno } => write!(
                f,
                "the system won't let a page of code be changed and run (errno {errno}); a \
                 security policy may forbid it"
            ),
        }
    }
}

impl std::error::Error for Refusal {}
