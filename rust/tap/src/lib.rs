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

#[cfg(any(target_arch = "x86_64", target_arch = "aarch64"))]
pub mod calibrate;
#[cfg(any(target_arch = "x86_64", target_arch = "aarch64"))]
pub mod clock;
pub mod collector;
#[cfg(any(target_arch = "x86_64", target_arch = "aarch64"))]
pub mod hook;
pub mod hot;
pub mod offsets;
pub mod patch;
pub mod ring;
pub mod scan;
pub mod symbols;
#[cfg(any(target_arch = "x86_64", target_arch = "aarch64"))]
pub mod tap;

/// The `stinter._tap` extension module: what the Python side can ask the tap.
///
/// Built only with the `extension` feature, which maturin turns on. Everything else
/// in the crate compiles and tests without Python.
#[cfg(feature = "extension")]
#[pyo3::pymodule(name = "_tap")]
mod tap_module {
    use pyo3::prelude::*;
    use pyo3::types::{PyAny, PyBytes, PyDict, PyList};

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

    /// Names the C function whose machine code holds `address`, or `None`.
    ///
    /// See [`symbols::function_at`].
    #[pyfunction]
    fn function_at(address: usize) -> Option<String> {
        symbols::function_at(address)
    }

    /// The interpreter function `immortalize` calls: internal, but exported.
    const IMMORTALIZER: &str = "_Py_SetImmortal";

    /// Makes an object immortal: its reference count is never changed again and it is
    /// never freed.
    ///
    /// Calls the interpreter's own `_Py_SetImmortal`, found by name. For the immortal
    /// experiment only (DESIGN.md §6.5): call it while no other thread can reach the
    /// object. Raises `RuntimeError` when the interpreter doesn't export the function;
    /// the object is then left as it was.
    #[pyfunction]
    fn immortalize(object: &Bound<'_, PyAny>) -> PyResult<()> {
        let address = symbols::symbol_address(IMMORTALIZER).ok_or_else(|| {
            pyo3::exceptions::PyRuntimeError::new_err(format!(
                "this interpreter doesn't export {IMMORTALIZER}"
            ))
        })?;
        // SAFETY: the address is the interpreter's `_Py_SetImmortal`, a C function that
        // takes one object pointer and returns nothing.
        let set_immortal = unsafe {
            std::mem::transmute::<usize, unsafe extern "C" fn(*mut pyo3::ffi::PyObject)>(address)
        };
        // SAFETY: `object` is a live object this thread holds a reference to, and this
        // thread is attached to the interpreter, which is all the function asks. It
        // rewrites the object's count fields in place; the caller keeps other threads
        // off the object, as the function's doc comment says.
        unsafe { set_immortal(object.as_ptr()) };
        Ok(())
    }

    /// Checks that an object's shared reference count is where the tap adds to it.
    ///
    /// Takes one reference to a fresh object the way the pin does and asks the
    /// interpreter whether it counted one more (DESIGN.md §6.6).
    #[cfg(any(target_arch = "x86_64", target_arch = "aarch64"))]
    fn shared_count_is_where_expected(py: Python<'_>) -> bool {
        use std::sync::atomic::{AtomicIsize, Ordering};

        use crate::offsets::{OB_REF_SHARED, ONE_SHARED_REFERENCE};

        let probe = PyList::empty(py);
        let object = probe.as_ptr();
        // SAFETY: `probe` is a live object this thread holds a reference to, and the
        // word at `OB_REF_SHARED` is inside every free-threaded object's header. If it
        // is the shared count, the interpreter sees one reference more; either way the
        // same amount is taken straight back, before anything else can see the object.
        unsafe {
            let shared = &*object.byte_add(OB_REF_SHARED).cast::<AtomicIsize>();
            let before = pyo3::ffi::Py_REFCNT(object);
            shared.fetch_add(ONE_SHARED_REFERENCE, Ordering::SeqCst);
            let after = pyo3::ffi::Py_REFCNT(object);
            shared.fetch_sub(ONE_SHARED_REFERENCE, Ordering::SeqCst);
            after == before + 1 && pyo3::ffi::Py_REFCNT(object) == before
        }
    }

    /// Starts sampling calls to `_Py_DecRefShared`, 1 in `rate`.
    ///
    /// `pin` says which of the objects sampled often from several threads are kept
    /// alive until `take_pinned` hands them over: `"harmless"` (only those a pin can't
    /// change the behaviour of), `"any"` or `"never"`; see [`crate::tap::Pin`]. Raises
    /// `ValueError` for any other word, and `RuntimeError` with the reason when the tap
    /// can't start; nothing in the process is changed then. See [`crate::tap::start`].
    ///
    /// The tap times its uncontended decrements on a fresh list made here, which only
    /// this thread ever sees (DESIGN.md §4.3).
    #[cfg(any(target_arch = "x86_64", target_arch = "aarch64"))]
    #[pyfunction]
    #[pyo3(signature = (rate = crate::tap::DEFAULT_RATE, pin = "harmless"))]
    fn start(py: Python<'_>, rate: u32, pin: &str) -> PyResult<()> {
        let pin = match pin {
            "harmless" => crate::tap::Pin::Harmless,
            "any" => crate::tap::Pin::Any,
            "never" => crate::tap::Pin::Never,
            other => {
                return Err(pyo3::exceptions::PyValueError::new_err(format!(
                    "pin must be \"harmless\", \"any\" or \"never\", not {other:?}"
                )));
            }
        };
        if !shared_count_is_where_expected(py) {
            return Err(pyo3::exceptions::PyRuntimeError::new_err(
                "an object's shared reference count isn't where this interpreter's \
                 header should have it",
            ));
        }
        let probe = PyList::empty(py);
        // SAFETY: `probe` is a live object this thread holds a reference to until the
        // call returns, and no other thread can reach it.
        unsafe { crate::tap::start(rate, pin, probe.as_ptr().cast()) }
            .map_err(pyo3::exceptions::PyRuntimeError::new_err)
    }

    /// Checks everything `start` checks and works the patch out, writing nothing.
    ///
    /// Returns a dict: `threads` (the program's threads now, None if they can't be
    /// counted); `problem` (the first interpreter internal that is missing or not as
    /// expected, else None); `patch` (None, or a dict of `address`, `replaced`, `jump`
    /// and `page`: the bytes the jump would replace and the nearby page it leads to);
    /// `patch_refusal` (why the entry can't be patched, else None); `code_pages`
    /// (`"changeable"`, `"refused"` or `"unknown"`, found on a private copy of the
    /// function's page) with `code_pages_step` and `code_pages_errno` when refused; and
    /// the timer: `ticks_per_second`, `uncontended_cycles`, `timer_cycles`,
    /// `calibration_calls`, all 0 when the function couldn't be found to time; and the
    /// look through the interpreter's file for copies of the decrement outside the
    /// hooked function: `inline_copies` (a list of function name and how many
    /// compare-and-swaps in it have the shape, or None when the file wasn't read),
    /// `inline_functions` (how many functions were read) and `inline_unread` (why it
    /// wasn't; None when it was, and when a `problem` stopped the look before it). Raises `RuntimeError` when the tap has already been started.
    /// See [`crate::tap::examine`].
    #[cfg(any(target_arch = "x86_64", target_arch = "aarch64"))]
    #[pyfunction]
    fn examine(py: Python<'_>) -> PyResult<Bound<'_, PyDict>> {
        use crate::patch::install::CodePages;

        let header = shared_count_is_where_expected(py);
        let probe = PyList::empty(py);
        // With the shared count somewhere else, timing the decrement would write over
        // another word of the header, so there is nothing to time it on.
        let timed = header.then(|| probe.as_ptr().cast());
        // SAFETY: `probe` is a live object this thread holds a reference to until the
        // call returns, and no other thread can reach it.
        let found = unsafe { crate::tap::examine(timed) }
            .map_err(pyo3::exceptions::PyRuntimeError::new_err)?;
        let result = PyDict::new(py);
        result.set_item("threads", found.threads)?;
        let problem = if header {
            found.internals
        } else {
            Some(String::from(
                "an object's shared reference count isn't where this interpreter's header \
                 should have it",
            ))
        };
        result.set_item("problem", problem)?;
        let (patch, refusal) = match found.patch {
            Some(Ok(planned)) => {
                let patch = PyDict::new(py);
                patch.set_item("address", planned.at)?;
                patch.set_item("replaced", PyBytes::new(py, &planned.replaced))?;
                patch.set_item("jump", PyBytes::new(py, &planned.jump))?;
                patch.set_item("page", planned.page)?;
                (Some(patch), None)
            }
            Some(Err(refusal)) => (None, Some(refusal)),
            None => (None, None),
        };
        result.set_item("patch", patch)?;
        result.set_item("patch_refusal", refusal)?;
        let (word, step, errno) = match found.code_pages {
            CodePages::Changeable => ("changeable", None, None),
            CodePages::Refused { step, errno } => ("refused", Some(step), Some(errno)),
            CodePages::Unknown => ("unknown", None, None),
        };
        result.set_item("code_pages", word)?;
        result.set_item("code_pages_step", step)?;
        result.set_item("code_pages_errno", errno)?;
        let timer = found.timer;
        result.set_item(
            "ticks_per_second",
            timer.map_or(0.0, |timer| timer.ticks_per_second),
        )?;
        set_ticks(
            &result,
            "uncontended_cycles",
            timer.map_or(0.0, |timer| timer.calibration.uncontended),
        )?;
        set_ticks(
            &result,
            "timer_cycles",
            timer.map_or(0.0, |timer| timer.calibration.timer),
        )?;
        result.set_item(
            "calibration_calls",
            timer.map_or(0, |timer| timer.calibration.calls),
        )?;
        match found.inline {
            Some(Ok(scan)) => {
                let copies: Vec<(String, usize)> = scan
                    .copies
                    .into_iter()
                    .map(|copy| (copy.function, copy.sites))
                    .collect();
                result.set_item("inline_copies", copies)?;
                result.set_item("inline_functions", scan.functions)?;
                result.set_item("inline_unread", py.None())?;
            }
            unread => {
                let why = unread.and_then(Result::err).map(|why| why.to_string());
                result.set_item("inline_copies", py.None())?;
                result.set_item("inline_functions", 0)?;
                result.set_item("inline_unread", why)?;
            }
        }
        Ok(result)
    }

    /// Returns the objects pinned since the last call, keyed by address.
    ///
    /// Each object arrives holding the one reference its pin took, so the address is
    /// safe to trust: the object has been alive since it was sampled. See
    /// [`crate::tap::take_pinned`].
    #[cfg(any(target_arch = "x86_64", target_arch = "aarch64"))]
    #[pyfunction]
    fn take_pinned(py: Python<'_>) -> PyResult<Bound<'_, PyDict>> {
        let pinned = PyDict::new(py);
        for address in crate::tap::take_pinned() {
            // SAFETY: the pin added one reference to the object at this address while a
            // caller still held its own, and nobody has released it since, so the
            // address is a live object and that reference is ours to hand to Python.
            let object = unsafe { Bound::from_owned_ptr(py, address as *mut pyo3::ffi::PyObject) };
            pinned.set_item(address, object)?;
        }
        Ok(pinned)
    }

    /// Stops recording. Returns whether the tap was running. See [`crate::tap::stop`].
    #[cfg(any(target_arch = "x86_64", target_arch = "aarch64"))]
    #[pyfunction]
    fn stop() -> bool {
        crate::tap::stop()
    }

    /// Stores a calibrated figure under `key`: a whole number of ticks where it is one,
    /// as a median always is, and a fraction where the calibration took a mean.
    #[cfg(any(target_arch = "x86_64", target_arch = "aarch64"))]
    fn set_ticks(result: &Bound<'_, PyDict>, key: &str, ticks: f64) -> PyResult<()> {
        if ticks.fract() == 0.0 {
            // The cast saturates, and a calibrated figure is never negative.
            result.set_item(key, ticks as u64)
        } else {
            result.set_item(key, ticks)
        }
    }

    /// Returns what the tap has seen: totals and the `limit` most sampled objects.
    ///
    /// See [`crate::tap::snapshot`]. Addresses are plain integers: nothing here turns
    /// one back into an object.
    #[cfg(any(target_arch = "x86_64", target_arch = "aarch64"))]
    #[pyfunction]
    #[pyo3(signature = (limit = 256))]
    fn snapshot(py: Python<'_>, limit: usize) -> PyResult<Bound<'_, PyDict>> {
        let seen = crate::tap::snapshot(limit);
        let objects = PyList::empty(py);
        for row in &seen.objects {
            let sites = PyList::empty(py);
            for at in &row.sites {
                let offset = (at.site.instr != crate::hook::NO_OFFSET).then_some(at.site.instr);
                sites.append((at.site.code, offset, at.site.caller, at.samples, at.threads))?;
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
            object.set_item("reused", row.reused)?;
            object.set_item("sites", sites)?;
            objects.append(object)?;
        }
        let result = PyDict::new(py);
        result.set_item("rate", seen.rate)?;
        result.set_item("running", seen.running)?;
        result.set_item("samples", seen.samples)?;
        result.set_item("dropped", seen.dropped)?;
        result.set_item("untracked", seen.untracked)?;
        result.set_item("preempted", seen.preempted)?;
        result.set_item("tracked", seen.tracked)?;
        result.set_item("threads", seen.threads)?;
        set_ticks(&result, "uncontended_cycles", seen.calibration.uncontended)?;
        set_ticks(&result, "timer_cycles", seen.calibration.timer)?;
        result.set_item("calibration_calls", seen.calibration.calls)?;
        result.set_item("cpu_seconds", seen.cpu_seconds)?;
        result.set_item("ticks_per_second", seen.ticks_per_second)?;
        result.set_item("objects", objects)?;
        Ok(result)
    }
}
