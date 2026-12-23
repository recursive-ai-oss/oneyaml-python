//! Native backend: binds the oneyaml engine to Python.
//!
//! Entry points run under `guarded`, so a Rust panic becomes a `YAMLError` instead of
//! unwinding into the interpreter. Every load owns its builder, and the few cached Python
//! classes are write-once cells; the only shared mutable state is the switch the tests use to
//! reach failure paths (see `hook`), which is off unless a test sets it.

use pyo3::prelude::*;

mod classes;
mod document;
mod errors;
mod events;
mod hook;
mod hybrid;
mod input;
mod keyhash;
mod keylimit;
mod limits;
mod ops;
mod options;
mod pydump;
mod pyevents;
mod pyvalue;
mod reader;
mod scalar;
mod tagcost;
mod writer;

use errors::guarded;

/// Parse a document with the engine and drop it; true when it parsed.
#[pyfunction]
fn probe(py: Python<'_>, data: &[u8]) -> PyResult<bool> {
    guarded(py, || {
        let Ok(text) = std::str::from_utf8(data) else {
            return Ok(false);
        };
        Ok(oneyaml::Document::parse(text).is_ok())
    })
}

/// Read YAML into Python objects: one document, or a list of all of them when `multi`.
///
/// `schema` is `"core"` (YAML 1.2), `"yaml11"` (the rules of PyYAML's safe loader) or `"text"`
/// (every scalar a string, tags ignored).
#[pyfunction]
#[pyo3(signature = (data, limits, multi, schema = "core"))]
fn load<'py>(
    py: Python<'py>,
    data: &Bound<'py, PyAny>,
    limits: &Bound<'py, PyAny>,
    multi: bool,
    schema: &str,
) -> PyResult<Bound<'py, PyAny>> {
    let mode = match schema {
        "core" => ops::Mode::Core,
        "yaml11" => ops::Mode::Yaml11,
        "text" => ops::Mode::Text,
        _ => {
            return Err(pyo3::exceptions::PyValueError::new_err(format!(
                "unknown schema {schema:?}"
            )));
        }
    };
    guarded(py, || reader::load(py, data, limits, multi, mode))
}

/// A Core load with `merge_keys=`, `parse_float=` or `tags=`: `(value,)`; None, before any
/// function has been called, when the caller has to build from the events; or an exception
/// this library found, not yet raised (see `options`).
#[pyfunction]
fn load_options<'py>(
    py: Python<'py>,
    data: &Bound<'py, PyAny>,
    limits: &Bound<'py, PyAny>,
    multi: bool,
    merge_keys: bool,
    parse_float: Option<Bound<'py, PyAny>>,
    tags: Option<Bound<'py, pyo3::types::PyDict>>,
) -> PyResult<Option<Bound<'py, PyAny>>> {
    let hooks =
        (parse_float.is_some() || tags.is_some()).then_some(reader::Hooks { parse_float, tags });
    guarded(py, || {
        options::load(py, data, limits, multi, merge_keys, hooks)
    })
}

/// Tell the loader which `Limits` object holds the defaults, so that a load with it need not
/// read its fields. False when the object does not hold the defaults this build knows.
#[pyfunction]
fn _use_default_limits(limits: &Bound<'_, PyAny>) -> PyResult<bool> {
    limits::Lim::register_default(limits)
}

/// Write Python objects as YAML text, one document each. `opts` is
/// `(indent, flow, explicit_start)`; `multi` only tells a stream from a single document.
#[pyfunction]
fn dump<'py>(
    py: Python<'py>,
    objs: &Bound<'py, pyo3::types::PyList>,
    opts: &Bound<'py, PyAny>,
    multi: bool,
) -> PyResult<Bound<'py, pyo3::types::PyString>> {
    let _ = multi;
    guarded(py, || writer::dump(py, objs, opts))
}

/// The body of one document in PyYAML's layout, or None when the value needs the general
/// writer (see `pydump`).
#[pyfunction]
#[pyo3(signature = (obj, marker, best_indent, best_width, allow_unicode, sort_keys, line_break))]
#[allow(clippy::too_many_arguments)]
fn pyyaml_body<'py>(
    py: Python<'py>,
    obj: &Bound<'py, PyAny>,
    marker: bool,
    best_indent: usize,
    best_width: usize,
    allow_unicode: bool,
    sort_keys: bool,
    line_break: &str,
) -> PyResult<Option<(Bound<'py, pyo3::types::PyString>, bool)>> {
    guarded(py, || {
        pydump::body(
            py,
            obj,
            marker,
            best_indent,
            best_width,
            allow_unicode,
            sort_keys,
            line_break,
        )
    })
}

/// Operations on the dump's on-path set since the last reset (a test reads it to check that
/// the work is linear in the size of the value).
#[pyfunction]
fn _dump_path_ops(reset: bool) -> usize {
    writer::path_ops(reset)
}

/// The event stream as yaml-test-suite notation lines.
#[pyfunction]
fn events_text<'py>(
    py: Python<'py>,
    data: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, pyo3::types::PyList>> {
    guarded(py, || events::events_text(py, data))
}

/// The event stream as the tuples the pure parser produces, for the node composer of the
/// PyYAML loaders.
#[pyfunction]
#[pyo3(name = "events")]
fn py_events<'py>(
    py: Python<'py>,
    data: &Bound<'py, PyAny>,
    limits: &Bound<'py, PyAny>,
    costs: Option<Bound<'py, pyo3::types::PyDict>>,
) -> PyResult<Bound<'py, pyo3::types::PyList>> {
    guarded(py, || pyevents::events(py, data, limits, costs))
}

/// A YAML 1.1 load in which registered constructors build some nodes: `(value,)`, or None when
/// the caller has to read the document node by node.
#[pyfunction]
fn load_hooked<'py>(
    py: Python<'py>,
    data: &Bound<'py, PyAny>,
    limits: &Bound<'py, PyAny>,
    hooks: &Bound<'py, PyAny>,
) -> PyResult<Option<Bound<'py, pyo3::types::PyTuple>>> {
    guarded(py, || hybrid::load_hooked(py, data, limits, hooks))
}

/// Run the engine over `data` and count its events, building nothing. This is what a load costs
/// before any Python object exists; the benchmarks use it to size the cost of building them.
#[pyfunction]
fn _parse_only<'py>(py: Python<'py>, data: &Bound<'py, PyAny>) -> PyResult<usize> {
    guarded(py, || events::count(py, data))
}

/// Panics on purpose, to show that the guard turns it into a `YAMLError`.
#[pyfunction]
fn _panic_probe(py: Python<'_>) -> PyResult<()> {
    guarded(py, || -> PyResult<()> {
        panic!("deliberate panic from _panic_probe");
    })
}

#[pyfunction]
fn _test_hook_is(what: u8) -> bool {
    hook::is(what)
}

#[pyfunction]
fn _test_prefixes_read() -> usize {
    hook::prefixes_read()
}

#[pyfunction]
fn _test_tag_text() -> usize {
    hook::tag_text()
}

/// Set one of the test switches (see `hook`); 0 turns them all off.
#[pyfunction]
fn _test_hook(what: u8) {
    hook::set(what);
}

// The only shared mutable state is the test switch, an atomic, so the module declares itself
// safe to use without the GIL (free-threaded builds keep the GIL off).
#[pymodule(gil_used = false)]
fn _native(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add("BACKEND", "native")?;
    m.add("ENGINE_VERSION", env!("ONEYAML_ENGINE_VERSION"))?;
    m.add_function(wrap_pyfunction!(probe, m)?)?;
    m.add_function(wrap_pyfunction!(load, m)?)?;
    m.add_function(wrap_pyfunction!(load_options, m)?)?;
    m.add_function(wrap_pyfunction!(_use_default_limits, m)?)?;
    m.add_function(wrap_pyfunction!(dump, m)?)?;
    m.add_function(wrap_pyfunction!(pyyaml_body, m)?)?;
    m.add_function(wrap_pyfunction!(_dump_path_ops, m)?)?;
    m.add_function(wrap_pyfunction!(document::parse, m)?)?;
    m.add_class::<document::Handle>()?;
    m.add_class::<document::Prepared>()?;
    m.add_function(wrap_pyfunction!(events_text, m)?)?;
    m.add_function(wrap_pyfunction!(py_events, m)?)?;
    m.add_function(wrap_pyfunction!(load_hooked, m)?)?;
    m.add_function(wrap_pyfunction!(_parse_only, m)?)?;
    m.add_function(wrap_pyfunction!(_panic_probe, m)?)?;
    m.add_function(wrap_pyfunction!(_test_hook, m)?)?;
    m.add_function(wrap_pyfunction!(_test_hook_is, m)?)?;
    m.add_function(wrap_pyfunction!(_test_tag_text, m)?)?;
    m.add_function(wrap_pyfunction!(_test_prefixes_read, m)?)?;
    Ok(())
}
