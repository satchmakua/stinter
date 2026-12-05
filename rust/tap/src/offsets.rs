//! Where the interpreter keeps the few fields the tap reads, taken from its own table.
//!
//! CPython publishes the layout of its internal structures in `_Py_DebugOffsets`, at the
//! start of `_PyRuntime`, so that debuggers and profilers don't hard-code them
//! ([pycore_debug_offsets.h], [PEP 768]). The table starts with a cookie and the
//! interpreter's version. The table's *own* layout changes between minor versions, so
//! the positions read here are per version and anything else is refused
//! (DESIGN.md §6.6, §6.7).
//!
//! [pycore_debug_offsets.h]: https://github.com/python/cpython/blob/3.15/Include/internal/pycore_debug_offsets.h
//! [PEP 768]: https://peps.python.org/pep-0768/

use std::fmt;

/// The eight bytes every `_Py_DebugOffsets` table starts with.
pub const COOKIE: &[u8; 8] = b"xdebugpy";

/// How many bytes of the table [`Layout::read`] needs: enough for every position below.
pub const TABLE_BYTES: usize = 512;

/// `ob_type`'s offset in the free-threaded object header, which the hook reads without
/// looking it up. The table has to agree.
pub const OB_TYPE: u64 = 24;

/// `ob_ref_shared`'s offset in the free-threaded object header: the atomic word a
/// thread that doesn't own the object adds to and takes from
/// ([object.h](https://github.com/python/cpython/blob/3.15/Include/object.h)).
pub const OB_REF_SHARED: usize = 16;

/// One reference in `ob_ref_shared`: the count sits above two flag bits
/// (`_Py_REF_SHARED_SHIFT` in
/// [refcount.h](https://github.com/python/cpython/blob/3.15/Include/refcount.h)).
pub const ONE_SHARED_REFERENCE: isize = 1 << 2;

/// The two flag bits below the count in `ob_ref_shared` (`_Py_REF_SHARED_FLAG_MASK` in
/// [refcount.h](https://github.com/python/cpython/blob/3.15/Include/refcount.h)).
///
/// They start at zero and only move forward (maybe weakly referenced, queued, merged)
/// while the object is alive, so a field with a flag set never reads zero again. That
/// matters because the interpreter's lock-free read gives up on a field that is exactly
/// zero (`_Py_TryIncRefShared` in
/// [pycore_object.h](https://github.com/python/cpython/blob/3.15/Include/internal/pycore_object.h)):
/// one more reference in a field with no flag set changes what that read does, and one
/// more in a field with a flag set changes nothing (DESIGN.md §4.4).
pub const SHARED_FLAGS: isize = ONE_SHARED_REFERENCE - 1;

/// Where the fields this module needs sit inside the table, for one minor version.
struct Positions {
    current_frame: usize,
    previous: usize,
    executable: usize,
    instr_ptr: usize,
    tlbc_index: usize,
    co_tlbc: usize,
    ob_type: usize,
}

/// Positions in 3.14's table, counted from
/// <https://github.com/python/cpython/blob/v3.14.10/Include/internal/pycore_debug_offsets.h>
/// and checked against a running 3.14.10.
const CPYTHON_3_14: Positions = Positions {
    current_frame: 208,
    previous: 256,
    executable: 264,
    instr_ptr: 272,
    tlbc_index: 304,
    co_tlbc: 392,
    ob_type: 408,
};

/// Positions in 3.15's table, counted from
/// <https://github.com/python/cpython/blob/v3.15.2/Include/internal/pycore_debug_offsets.h>
/// and checked against a running 3.15.2.
const CPYTHON_3_15: Positions = Positions {
    current_frame: 208,
    previous: 320,
    executable: 328,
    instr_ptr: 336,
    tlbc_index: 368,
    co_tlbc: 456,
    ob_type: 472,
};

/// The offsets the sampling path uses to find the current Python frame.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Layout {
    /// `current_frame` in the thread state.
    pub current_frame: usize,
    /// `previous` in a frame: the frame that called it.
    pub previous: usize,
    /// `f_executable` (the code object, as a tagged reference) in a frame.
    pub executable: usize,
    /// `instr_ptr` in a frame.
    pub instr_ptr: usize,
    /// `tlbc_index` in a frame: which of the code object's per-thread copies of its
    /// bytecode the frame is running. A 32-bit integer.
    pub tlbc_index: usize,
    /// `co_tlbc` in a code object: the array of those copies.
    pub co_tlbc: usize,
}

/// Why the interpreter's table can't be used.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Mismatch {
    /// Fewer than [`TABLE_BYTES`] bytes were given.
    Short,
    /// The table doesn't start with [`COOKIE`].
    Cookie,
    /// The interpreter is a version whose table layout isn't known.
    Version {
        /// The major version the table reports.
        major: u8,
        /// The minor version the table reports.
        minor: u8,
    },
    /// The table says the interpreter isn't a free-threaded build.
    NotFreeThreaded,
    /// A field isn't where the hook's machine code assumes, or is implausibly far.
    Field {
        /// The field's name.
        name: &'static str,
        /// The offset the table gives.
        offset: u64,
    },
}

impl fmt::Display for Mismatch {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Short => write!(f, "the interpreter's debug-offsets table is cut short"),
            Self::Cookie => write!(
                f,
                "the interpreter's debug-offsets table has the wrong cookie"
            ),
            Self::Version { major, minor } => {
                write!(
                    f,
                    "no debug-offsets layout is known for Python {major}.{minor}"
                )
            }
            Self::NotFreeThreaded => {
                write!(
                    f,
                    "the debug-offsets table says this isn't a free-threaded build"
                )
            }
            Self::Field { name, offset } => {
                write!(
                    f,
                    "the debug-offsets table puts {name} at {offset}, which I don't trust"
                )
            }
        }
    }
}

impl std::error::Error for Mismatch {}

fn word(table: &[u8], position: usize) -> u64 {
    let mut bytes = [0; 8];
    bytes.copy_from_slice(&table[position..position + 8]);
    u64::from_ne_bytes(bytes)
}

impl Layout {
    /// Reads the layout from the first [`TABLE_BYTES`] bytes of `_PyRuntime`.
    ///
    /// # Errors
    ///
    /// A [`Mismatch`] if the cookie is wrong, the version isn't 3.14 or 3.15, the build
    /// isn't free-threaded, `ob_type` isn't at [`OB_TYPE`], or an offset is larger than
    /// any real structure.
    pub fn read(table: &[u8]) -> Result<Self, Mismatch> {
        if table.len() < TABLE_BYTES {
            return Err(Mismatch::Short);
        }
        if &table[..8] != COOKIE {
            return Err(Mismatch::Cookie);
        }
        // PY_VERSION_HEX: major in the top byte, then minor.
        let version = word(table, 8);
        let (major, minor) = ((version >> 24) as u8, (version >> 16) as u8);
        let positions = match (major, minor) {
            (3, 14) => &CPYTHON_3_14,
            (3, 15) => &CPYTHON_3_15,
            _ => return Err(Mismatch::Version { major, minor }),
        };
        if word(table, 16) != 1 {
            return Err(Mismatch::NotFreeThreaded);
        }
        let ob_type = word(table, positions.ob_type);
        if ob_type != OB_TYPE {
            return Err(Mismatch::Field {
                name: "ob_type",
                offset: ob_type,
            });
        }
        let field = |name, position| {
            let offset = word(table, position);
            // Real thread states and frames are well under a page.
            if offset < 4096 && offset.is_multiple_of(8) {
                Ok(offset as usize)
            } else {
                Err(Mismatch::Field { name, offset })
            }
        };
        Ok(Self {
            current_frame: field("current_frame", positions.current_frame)?,
            previous: field("previous", positions.previous)?,
            executable: field("f_executable", positions.executable)?,
            instr_ptr: field("instr_ptr", positions.instr_ptr)?,
            tlbc_index: field("tlbc_index", positions.tlbc_index)?,
            co_tlbc: field("co_tlbc", positions.co_tlbc)?,
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// A table shaped like the real one: (position, value) pairs over zeroes.
    fn table(version: u64, fields: &[(usize, u64)]) -> Vec<u8> {
        let mut bytes = vec![0; TABLE_BYTES];
        bytes[..8].copy_from_slice(COOKIE);
        bytes[8..16].copy_from_slice(&version.to_ne_bytes());
        bytes[16..24].copy_from_slice(&1u64.to_ne_bytes());
        for &(position, value) in fields {
            bytes[position..position + 8].copy_from_slice(&value.to_ne_bytes());
        }
        bytes
    }

    // The values a running 3.15.2 and 3.14.10 report at the positions above.
    const REAL_3_15_2: [(usize, u64); 7] = [
        (208, 72),
        (320, 8),
        (328, 0),
        (336, 56),
        (368, 72),
        (456, 224),
        (472, 24),
    ];
    const REAL_3_14_10: [(usize, u64); 7] = [
        (208, 72),
        (256, 8),
        (264, 0),
        (272, 56),
        (304, 72),
        (392, 224),
        (408, 24),
    ];
    const EXPECTED: Layout = Layout {
        current_frame: 72,
        previous: 8,
        executable: 0,
        instr_ptr: 56,
        tlbc_index: 72,
        co_tlbc: 224,
    };

    #[test]
    fn reads_both_supported_versions() {
        assert_eq!(
            Layout::read(&table(0x030f_02f0, &REAL_3_15_2)),
            Ok(EXPECTED)
        );
        assert_eq!(
            Layout::read(&table(0x030e_0af0, &REAL_3_14_10)),
            Ok(EXPECTED)
        );
    }

    #[test]
    fn refuses_what_it_does_not_recognise() {
        let good = table(0x030f_02f0, &REAL_3_15_2);
        assert_eq!(Layout::read(&good[..100]), Err(Mismatch::Short));

        let mut wrong_cookie = good.clone();
        wrong_cookie[0] = b'y';
        assert_eq!(Layout::read(&wrong_cookie), Err(Mismatch::Cookie));

        assert_eq!(
            Layout::read(&table(0x0310_00a1, &REAL_3_15_2)),
            Err(Mismatch::Version {
                major: 3,
                minor: 16
            })
        );
        assert_eq!(
            Layout::read(&table(0x030d_00f0, &REAL_3_15_2)),
            Err(Mismatch::Version {
                major: 3,
                minor: 13
            })
        );

        let mut with_gil = good.clone();
        with_gil[16] = 0;
        assert_eq!(Layout::read(&with_gil), Err(Mismatch::NotFreeThreaded));

        // 3.15's values read with 3.14's positions: ob_type isn't where 3.14 has it.
        assert_eq!(
            Layout::read(&table(0x030e_0af0, &REAL_3_15_2)),
            Err(Mismatch::Field {
                name: "ob_type",
                offset: 0
            })
        );
        assert_eq!(
            Layout::read(&table(
                0x030f_02f0,
                &[(208, 72), (328, 0), (336, 1 << 20), (472, 24)]
            )),
            Err(Mismatch::Field {
                name: "instr_ptr",
                offset: 1 << 20
            })
        );
    }
}
