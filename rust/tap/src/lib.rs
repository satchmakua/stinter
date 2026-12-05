//! Stinter's tap: the native half that runs inside the profiled interpreter.
//!
//! The tap is built as the Python extension module `stinter._tap`. It finds the
//! interpreter's `_Py_DecRefShared`, patches its entry so every call passes through a
//! hook, samples about 1 call in 64 into per-thread ring buffers, and collects the
//! samples into per-object tables (DESIGN.md §4).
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

pub mod collector;
#[cfg(target_arch = "x86_64")]
pub mod hook;
pub mod offsets;
pub mod patch;
pub mod ring;
pub mod symbols;
#[cfg(target_arch = "x86_64")]
pub mod tap;

/// The `stinter._tap` extension module: what the Python side can ask the tap.
///
/// Built only with the `extension` feature, which maturin turns on. Everything else
/// in the crate compiles and tests without Python.
#[cfg(feature = "extension")]
#[pyo3::pymodule(name = "_tap")]
mod tap_module {
    use pyo3::prelude::*;
    use pyo3::types::{PyBytes, PyDict, PyList};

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

    /// Starts sampling calls to `_Py_DecRefShared`, 1 in `rate`.
    ///
    /// Raises `RuntimeError` with the reason when the tap can't start; nothing in the
    /// process is changed then. See [`crate::tap::start`].
    #[cfg(target_arch = "x86_64")]
    #[pyfunction]
    #[pyo3(signature = (rate = crate::tap::DEFAULT_RATE))]
    fn start(rate: u32) -> PyResult<()> {
        crate::tap::start(rate).map_err(pyo3::exceptions::PyRuntimeError::new_err)
    }

    /// Stops recording. Returns whether the tap was running. See [`crate::tap::stop`].
    #[cfg(target_arch = "x86_64")]
    #[pyfunction]
    fn stop() -> bool {
        crate::tap::stop()
    }

    /// Returns what the tap has seen: totals and the `limit` most sampled objects.
    ///
    /// See [`crate::tap::snapshot`]. Addresses are plain integers: nothing here turns
    /// one back into an object.
    #[cfg(target_arch = "x86_64")]
    #[pyfunction]
    #[pyo3(signature = (limit = 256))]
    fn snapshot(py: Python<'_>, limit: usize) -> PyResult<Bound<'_, PyDict>> {
        let seen = crate::tap::snapshot(limit);
        let objects = PyList::empty(py);
        for row in &seen.objects {
            let sites = PyList::empty(py);
            for (site, count) in &row.sites {
                sites.append((site.code, site.instr, site.caller, *count))?;
            }
            let object = PyDict::new(py);
            object.set_item("address", row.address)?;
            object.set_item("type", row.ty)?;
            object.set_item("samples", row.samples)?;
            object.set_item("threads", row.threads)?;
            object.set_item("cycles", row.cycles)?;
            object.set_item("median_cycles", row.median_cycles)?;
            object.set_item("windows", row.windows)?;
            object.set_item("overlap_windows", row.overlap_windows)?;
            object.set_item("sites", sites)?;
            objects.append(object)?;
        }
        let result = PyDict::new(py);
        result.set_item("rate", seen.rate)?;
        result.set_item("running", seen.running)?;
        result.set_item("samples", seen.samples)?;
        result.set_item("dropped", seen.dropped)?;
        result.set_item("untracked", seen.untracked)?;
        result.set_item("tracked", seen.tracked)?;
        result.set_item("objects", objects)?;
        Ok(result)
    }
}
