//! The input of a load: text, or bytes decoded per YAML 1.2.2 section 5.2.

use pyo3::buffer::PyBuffer;
use pyo3::exceptions::PyTypeError;
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyString};

use crate::errors::{locate, raise};

fn too_large(py: Python<'_>, n: usize, max_input: usize) -> PyErr {
    raise(
        py,
        &format!("the input is {n} bytes; the limit is {max_input}"),
        "limit",
        None,
        None,
    )
}

/// The text of the input, whichever way it came in.
pub fn with_text<'py, T>(
    py: Python<'py>,
    data: &Bound<'py, PyAny>,
    max_input: usize,
    f: impl FnOnce(&str) -> PyResult<T>,
) -> PyResult<T> {
    if let Ok(s) = data.cast::<PyString>() {
        let Ok(text) = s.to_str() else {
            return Err(raise(
                py,
                "the string holds a lone surrogate, which is not text",
                "encoding",
                None,
                None,
            ));
        };
        if text.len() > max_input {
            return Err(too_large(py, text.len(), max_input));
        }
        return f(text);
    }
    if let Ok(b) = data.cast::<PyBytes>() {
        return from_bytes(py, b.as_bytes(), max_input, f);
    }
    // Any other object with a byte buffer (bytearray, memoryview, array of bytes) is read as
    // bytes; the copy leaves the buffer free while the load runs.
    if let Ok(buf) = PyBuffer::<u8>::get(data) {
        let bytes = buf.to_vec(py)?;
        drop(buf);
        return from_bytes(py, &bytes, max_input, f);
    }
    Err(PyTypeError::new_err(format!(
        "expected str or bytes, not {}",
        data.get_type().name()?
    )))
}

fn from_bytes<T>(
    py: Python<'_>,
    bytes: &[u8],
    max_input: usize,
    f: impl FnOnce(&str) -> PyResult<T>,
) -> PyResult<T> {
    if bytes.len() > max_input {
        return Err(too_large(py, bytes.len(), max_input));
    }
    match oneyaml_syntax::decode_strict(bytes) {
        Ok(d) => f(d.text()),
        Err(e) => {
            let (diag, so_far) = *e;
            Err(encoding_error(
                py,
                &diag.message,
                diag.primary.span.start,
                &so_far,
                None,
            ))
        }
    }
}

const BOM: char = '\u{feff}';

fn blank_or_comment(line: &str) -> bool {
    let rest = line.trim_start_matches([' ', '\t']);
    rest.is_empty() || rest.starts_with('#')
}

fn marker(line: &str) -> Option<&str> {
    let rest = line
        .strip_prefix("---")
        .or_else(|| line.strip_prefix("..."))?;
    (rest.is_empty() || rest.starts_with([' ', '\t'])).then_some(rest)
}

/// Whether every line of `before` belongs to the prefix of one document: only marks, blank
/// lines and comments back to the start of the stream or to a document end marker.
fn in_prefix(before: &str) -> bool {
    for line in before.rsplit(['\n', '\r']) {
        if line.starts_with("...") && marker(line).is_some_and(blank_or_comment) {
            return true;
        }
        if !blank_or_comment(line.trim_start_matches(BOM)) {
            return false;
        }
    }
    true
}

/// How many byte order marks open the line of the byte at `at` without taking a column: those
/// that begin a document prefix. (The marks that open the stream are `locate`'s to skip.)
fn prefix_marks(text: &str, at: usize) -> usize {
    let Some(head) = text.get(..at) else { return 0 };
    let Some(start) = head.rfind(['\n', '\r']).map(|i| i + 1) else {
        return 0;
    };
    let line = &head[start..];
    let rest = line.trim_start_matches(BOM);
    let marks = (line.len() - rest.len()) / BOM.len_utf8();
    if marks > 0
        && (marker(rest).is_some() || blank_or_comment(rest) || in_prefix(&head[..start - 1]))
    {
        marks
    } else {
        0
    }
}

/// A decoding error. The engine puts the text decoded up to the bad byte in `so_far`; the error
/// is at the first ill-formed byte, and the column counts the characters before it.
pub fn encoding_error(
    py: Python<'_>,
    message: &str,
    at: usize,
    so_far: &str,
    events: Option<Vec<String>>,
) -> PyErr {
    let at_line = locate(so_far, at)
        .map(|(line, column, offset)| (line, column - prefix_marks(so_far, at), offset));
    raise(py, message, "encoding", at_line, events)
}
