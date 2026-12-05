//! Stinter's tap: the native half that runs inside the profiled interpreter.
//!
//! The tap is built as the Python extension module `stinter._tap`. Today it only
//! looks: it finds the interpreter functions the sampler will hook and reads the
//! machine code they start with, which is what `stinter doctor` reports. The hook,
//! the ring buffers and the collector described in DESIGN.md §4 grow from here.
//!
//! The tap knows nothing about reports, and nothing in it may run Python on the
//! path a profiled thread takes (DESIGN.md §5).
//!
//! ```
//! use stinter_tap::symbols::symbol_address;
//!
//! // Outside a Python process the interpreter's symbols aren't there to find.
//! assert!(symbol_address("stinter_no_such_symbol").is_none());
//! ```

#[cfg(not(target_os = "linux"))]
compile_error!(
    "Stinter's tap builds on Linux only (DESIGN.md §3.2). On Windows, build inside WSL2."
);

pub mod patch;
pub mod symbols;

/// The `stinter._tap` extension module: what the Python side can ask the tap.
///
/// Built only with the `extension` feature, which maturin turns on. Everything else
/// in the crate compiles and tests without Python.
#[cfg(feature = "extension")]
#[pyo3::pymodule(name = "_tap")]
mod tap_module {
    use pyo3::prelude::*;
    use pyo3::types::PyBytes;

    use crate::symbols;

    /// Returns the address of an exported symbol in this process, or `None`.
    ///
    /// See [`symbols::symbol_address`].
    #[pyfunction]
    fn symbol_address(name: &str) -> Option<usize> {
        symbols::symbol_address(name)
    }

    /// Returns the first bytes of an exported function's machine code, or `None`.
    ///
    /// See [`symbols::entry_bytes`].
    #[pyfunction]
    fn entry_bytes<'py>(py: Python<'py>, name: &str, length: usize) -> Option<Bound<'py, PyBytes>> {
        symbols::entry_bytes(name, length).map(|code| PyBytes::new(py, &code))
    }

    /// The most bytes `entry_bytes` will read.
    #[pymodule_export]
    const MAX_ENTRY_BYTES: usize = symbols::MAX_ENTRY_BYTES;
}
