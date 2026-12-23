//! Python-side classes the binding builds values from, looked up once.
//!
//! Each cell is written at most once, under the interpreter's own initialisation lock
//! (`PyOnceLock`), and only read afterwards; that is safe with the GIL off.

use pyo3::prelude::*;
use pyo3::sync::PyOnceLock;

static MAKE_ERROR: PyOnceLock<Py<PyAny>> = PyOnceLock::new();
static MAKE_PATCH_ERROR: PyOnceLock<Py<PyAny>> = PyOnceLock::new();
static TAGGED: PyOnceLock<Py<PyAny>> = PyOnceLock::new();
static FROZEN_MAPPING: PyOnceLock<Py<PyAny>> = PyOnceLock::new();
static VIEW: PyOnceLock<Py<PyAny>> = PyOnceLock::new();
static FREEZE: PyOnceLock<Py<PyAny>> = PyOnceLock::new();
static WIDE_FLOAT: PyOnceLock<Py<PyAny>> = PyOnceLock::new();
static INT_TEXT: PyOnceLock<Py<PyAny>> = PyOnceLock::new();
static TAGGED_PARTS: PyOnceLock<Py<PyAny>> = PyOnceLock::new();
static FROZEN_ENTRIES: PyOnceLock<Py<PyAny>> = PyOnceLock::new();
static CONSTRUCT: PyOnceLock<Py<PyAny>> = PyOnceLock::new();
static REJECT: PyOnceLock<Py<PyAny>> = PyOnceLock::new();
static SEXAGESIMAL: PyOnceLock<Py<PyAny>> = PyOnceLock::new();
static BIG_INT: PyOnceLock<Py<PyAny>> = PyOnceLock::new();

fn lookup<'py>(
    py: Python<'py>,
    cell: &'static PyOnceLock<Py<PyAny>>,
    module: &str,
    name: &str,
) -> PyResult<&'py Bound<'py, PyAny>> {
    let obj = cell.get_or_try_init(py, || {
        PyResult::Ok(py.import(module)?.getattr(name)?.unbind())
    })?;
    Ok(obj.bind(py))
}

pub fn make_error<'py>(py: Python<'py>) -> PyResult<&'py Bound<'py, PyAny>> {
    lookup(py, &MAKE_ERROR, "oneyaml._errors", "make_error")
}

pub fn make_patch_error<'py>(py: Python<'py>) -> PyResult<&'py Bound<'py, PyAny>> {
    lookup(py, &MAKE_PATCH_ERROR, "oneyaml._errors", "make_patch_error")
}

pub fn tagged<'py>(py: Python<'py>) -> PyResult<&'py Bound<'py, PyAny>> {
    lookup(py, &TAGGED, "oneyaml._types", "Tagged")
}

pub fn frozen_mapping<'py>(py: Python<'py>) -> PyResult<&'py Bound<'py, PyAny>> {
    lookup(py, &FROZEN_MAPPING, "oneyaml._types", "FrozenMapping")
}

/// The base class of the views of a document.
pub fn view<'py>(py: Python<'py>) -> PyResult<&'py Bound<'py, PyAny>> {
    lookup(py, &VIEW, "oneyaml._document", "_Node")
}

pub fn freeze<'py>(py: Python<'py>) -> PyResult<&'py Bound<'py, PyAny>> {
    lookup(py, &FREEZE, "oneyaml._types", "freeze")
}

/// The float subclass of a mapping key that a double cannot hold.
pub fn wide_float<'py>(py: Python<'py>) -> PyResult<&'py Bound<'py, PyAny>> {
    lookup(py, &WIDE_FLOAT, "oneyaml._types", "WideFloat")
}

/// The exact number of a `WideFloat`, which is how it is written; None for any other object.
pub fn wide_text(obj: &Bound<'_, PyAny>) -> PyResult<Option<String>> {
    if !obj.get_type().is(wide_float(obj.py())?) {
        return Ok(None);
    }
    Ok(Some(obj.getattr("exact")?.extract()?))
}

pub fn big_int<'py>(py: Python<'py>) -> PyResult<&'py Bound<'py, PyAny>> {
    lookup(py, &BIG_INT, "oneyaml._types", "big_int")
}

pub fn int_text<'py>(py: Python<'py>) -> PyResult<&'py Bound<'py, PyAny>> {
    lookup(py, &INT_TEXT, "oneyaml._types", "int_text")
}

/// The stored tag and value of a value whose real type is a `Tagged`, whatever a subclass does
/// with attribute lookup; a `TypeError` when it has none.
pub fn tagged_parts<'py>(
    v: &Bound<'py, PyAny>,
) -> PyResult<(Bound<'py, PyAny>, Bound<'py, PyAny>)> {
    lookup(v.py(), &TAGGED_PARTS, "oneyaml._types", "tagged_parts")?
        .call1((v,))?
        .extract()
}

/// The dict behind a frozen mapping; a `TypeError` when it has none.
pub fn frozen_entries<'py>(v: &Bound<'py, PyAny>) -> PyResult<Bound<'py, PyAny>> {
    lookup(v.py(), &FROZEN_ENTRIES, "oneyaml._types", "frozen_entries")?.call1((v,))
}

/// The function that builds the values of the YAML 1.1 mode's tags.
pub fn construct<'py>(py: Python<'py>) -> PyResult<&'py Bound<'py, PyAny>> {
    lookup(py, &CONSTRUCT, "oneyaml._yaml11", "construct")
}

/// The exception that function raises for a value that does not fit its tag.
pub fn reject<'py>(py: Python<'py>) -> PyResult<&'py Bound<'py, PyAny>> {
    lookup(py, &REJECT, "oneyaml._yaml11", "Reject")
}

/// Base-60 integers too long for 64 bits.
pub fn sexagesimal<'py>(py: Python<'py>) -> PyResult<&'py Bound<'py, PyAny>> {
    lookup(py, &SEXAGESIMAL, "oneyaml._yaml11", "sexagesimal_int")
}
