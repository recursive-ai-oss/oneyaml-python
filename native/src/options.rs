//! `load_options`: a Core-schema load with `merge_keys=`, `parse_float=` or `tags=`, straight
//! into Python objects.
//!
//! `merge_keys` alone is a load like any other. With functions to call, two things differ.
//! They must not run on a document that turns out to be malformed, so the whole input is
//! translated before the first object is built. And what a function returns can be anything,
//! so wherever that could change how the document reads (a mapping key, a merge source, a node
//! an alias copies) this gives up, before any function has run, and the caller builds the values
//! from the events with the pure builder, which handles every such case.

use crate::keyhash::reset;
use std::collections::{HashMap, HashSet};

use oneyaml::Settings;
use oneyaml_syntax::event::EventKind;
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyTuple};

use crate::errors::{Fail, to_pyerr};
use crate::input::with_text;
use crate::limits::Lim;
use crate::ops::{self, Conv, Op};
use crate::reader::{Builder, Hooks, R, poll_signals, run};
use crate::tagcost::TagMeter;

/// Events between looks for a pending signal.
const SIGNAL_EVERY: usize = 4096;

/// `(value,)`, None, or one of this library's own errors as a value rather than raised: the
/// caller has to tell it from whatever a function of the caller's raised, which passes through
/// as it is.
pub fn load<'py>(
    py: Python<'py>,
    data: &Bound<'py, PyAny>,
    limits: &Bound<'py, PyAny>,
    multi: bool,
    merge_keys: bool,
    hooks: Option<Hooks<'py>>,
) -> PyResult<Option<Bound<'py, PyAny>>> {
    let lim = Lim::of(limits)?;
    let mut raised_by_caller = false;
    let got = with_text(py, data, lim.input, |text| {
        let settings = lim.settings();
        let tags = hooks.as_ref().map(|h| h.tags.clone());
        let mut builder = Builder::with_options(py, lim, multi, merge_keys, hooks);
        let conv = builder.conv();
        let built = match tags {
            None => run(py, text, &settings, &mut builder).map(|()| true),
            Some(tags) => hooked(py, text, conv, &settings, tags.as_ref(), &mut builder),
        };
        match built {
            Ok(true) => Ok(Some(PyTuple::new(py, [builder.finish()?])?.into_any())),
            Ok(false) | Err(Fail::Fallback) => Ok(None),
            Err(f) => {
                raised_by_caller = matches!(f, Fail::Py(_));
                Err(to_pyerr(py, text, f, None))
            }
        }
    });
    match got {
        Err(e) if !raised_by_caller => Ok(Some(e.into_value(py).into_bound(py).into_any())),
        got => got,
    }
}

/// Translate everything, then build, calling the functions. What the pure parser reports before
/// it builds anything (a syntax error, an unknown alias) is reported before any call; a value that
/// does not fit its tag is met while building, as there. False when the pure builder is
/// needed.
fn hooked<'py, 's>(
    py: Python<'py>,
    text: &'s str,
    conv: Conv,
    settings: &Settings,
    tags: Option<&Bound<'py, PyDict>>,
    builder: &mut Builder<'py, 's>,
) -> R<bool> {
    let mut all = Vec::new();
    // The anchor names of the current document, to find an alias that has none.
    let mut names: HashSet<&str> = HashSet::new();
    let mut meter = TagMeter::default();
    let lim = builder.lim();
    for (n, ev) in oneyaml_syntax::events_with(text, settings).enumerate() {
        if n % SIGNAL_EVERY == SIGNAL_EVERY - 1 {
            poll_signals(py)?;
        }
        if let Some(anchor) = ev.anchor() {
            names.insert(anchor.name);
        }
        match ev.kind() {
            EventKind::DocumentStart { .. } => reset!(names),
            EventKind::Alias => {
                if let Some(name) = ev.alias_name()
                    && !names.contains(name)
                {
                    let message = format!("alias *{name} has no anchor");
                    return Err(Fail::new("syntax", message, ev.span().start));
                }
            }
            _ => {}
        }
        match meter.event(&ev, &lim) {
            Ok(None) => {}
            Ok(Some(c)) => all.push(Op::Charge(c)),
            // Met while building, after what comes before it.
            Err(f) => {
                all.push(Op::Fail(f));
                break;
            }
        }
        match ops::translate(&ev, conv) {
            Some(Op::Fail(f)) if ev.is_error() || f.category == "unresolved-tag" => {
                return Err(Fail::new(f.category, f.message, f.at));
            }
            Some(op) => all.push(op),
            None => {}
        }
    }
    if needs_events(&all, tags)? {
        return Ok(false);
    }
    for (n, op) in all.into_iter().enumerate() {
        if n % SIGNAL_EVERY == SIGNAL_EVERY - 1 {
            poll_signals(py)?;
        }
        builder.feed(op)?;
    }
    poll_signals(py)?;
    Ok(true)
}

/// A collection still open while the ops are looked over.
struct Open {
    map: bool,
    /// Where to note, when it closes, whether the anchor on it covers a call.
    anchor: Option<usize>,
    /// Nodes placed in it so far; in a mapping an even count means a key comes next.
    children: usize,
    /// A function will be called for it or for something inside it.
    hooked: bool,
    /// It is the value of a `<<` key, or inside one.
    merged: bool,
    /// Its last key was `<<`.
    merge_next: bool,
}

/// Whether what the functions return could matter to how the document is read.
fn needs_events(all: &[Op<'_>], tags: Option<&Bound<'_, PyDict>>) -> R<bool> {
    let tagged = |tag: Option<&str>| -> PyResult<bool> {
        match (tags, tag) {
            (Some(tags), Some(tag)) => tags.contains(tag),
            _ => Ok(false),
        }
    };
    // Scanning goes on once this is set: an unknown alias further on must still be reported
    // before any call.
    let mut needs = false;
    let mut stack: Vec<Open> = Vec::new();
    // An anchor names the latest node that began under it, so it is registered when the node
    // begins; `calls` says whether that node holds anything a function is called for.
    let mut anchors: HashMap<&str, usize> = HashMap::new();
    let mut calls: Vec<bool> = Vec::new();
    for op in all {
        let (is_key, merged) = match stack.last() {
            Some(f) => (
                f.map && f.children % 2 == 0,
                f.merged || (f.merge_next && f.children % 2 == 1),
            ),
            None => (false, false),
        };
        let (hooked, anchor) = match op {
            Op::DocStart(_) => {
                reset!(anchors);
                calls.clear();
                continue;
            }
            Op::DocEnd | Op::Charge(_) => continue,
            // Building stops here.
            Op::Fail(_) => break,
            Op::Open { map, props, .. } => {
                if is_key {
                    needs = true;
                }
                let (anchor, tag) = match props {
                    Some(p) => (p.anchor, p.custom.as_deref()),
                    None => (None, None),
                };
                let anchor = anchor.map(|name| {
                    anchors.insert(name, calls.len());
                    calls.push(false);
                    calls.len() - 1
                });
                let hooked = tagged(tag)?;
                if hooked && merged {
                    needs = true;
                }
                stack.push(Open {
                    map: *map,
                    anchor,
                    children: 0,
                    hooked,
                    merged,
                    merge_next: false,
                });
                continue;
            }
            Op::Close => match stack.pop() {
                Some(f) => (f.hooked, f.anchor),
                None => continue,
            },
            // An alias copies what it names, and is charged for it by what was built.
            Op::Alias(name, _) => {
                if anchors.get(name).and_then(|&i| calls.get(i)) == Some(&true) {
                    needs = true;
                }
                (false, None)
            }
            Op::Prop(p, _) => {
                if matches!(p.inner, Op::Num(_, 1, _)) {
                    needs = true;
                }
                let hooked = matches!(p.inner, Op::Num(_, 0, _)) || tagged(p.custom.as_deref())?;
                if hooked && (is_key || merged) {
                    needs = true;
                }
                if let Some(name) = p.anchor {
                    anchors.insert(name, calls.len());
                    calls.push(hooked);
                }
                (hooked, None)
            }
            Op::Num(_, 1, _) => {
                needs = true;
                (false, None)
            }
            Op::Num(_, 0, _) => {
                if is_key || merged {
                    needs = true;
                }
                (true, None)
            }
            _ => (false, None),
        };
        if let Some(slot) = anchor.and_then(|i| calls.get_mut(i)) {
            *slot = hooked;
        }
        if let Some(f) = stack.last_mut() {
            // The key is the node at an even place, closed collections included.
            if f.map && f.children % 2 == 0 {
                f.merge_next = match op {
                    Op::Merge(..) => true,
                    Op::Prop(p, _) => matches!(p.inner, Op::Merge(..)),
                    _ => false,
                };
            }
            f.children += 1;
            f.hooked |= hooked;
        }
    }
    Ok(needs)
}
