//! `Limits.key_collisions` where the values are built: the same checks, on the same keys, as
//! the pure backend makes (`oneyaml._hashes`).

use pyo3::prelude::*;
use pyo3::types::{PyDict, PyString};

use crate::errors::Fail;
use crate::limits::{COLLIDING, FREE_KEYS, KeyTable};
use crate::reader::R;

fn over(at: usize) -> Fail {
    Fail::new("limit", COLLIDING, at)
}

fn add(table: &mut KeyTable, key: &Bound<'_, PyAny>, at: usize) -> R<()> {
    if table.add(key.hash()?, key.is_exact_instance_of::<PyString>()) {
        Ok(())
    } else {
        Err(over(at))
    }
}

/// The keys of one mapping as it is filled. Nothing is kept until it has more keys that are
/// not strings than can matter.
#[derive(Default)]
pub struct Keys {
    others: usize,
    table: Option<Box<KeyTable>>,
}

impl Keys {
    /// Call before `key` is set in `dict`.
    pub fn admit(
        &mut self,
        dict: &Bound<'_, PyDict>,
        key: &Bound<'_, PyAny>,
        cap: usize,
        at: usize,
    ) -> R<()> {
        let other = !key.is_exact_instance_of::<PyString>();
        if (self.table.is_none() && !other) || dict.contains(key)? {
            return Ok(());
        }
        if let Some(table) = &mut self.table {
            return add(table, key, at);
        }
        self.others += 1;
        if self.others > FREE_KEYS {
            let mut table = Box::new(KeyTable::new(cap));
            for (k, _) in dict.iter() {
                add(&mut table, &k, at)?;
            }
            add(&mut table, key, at)?;
            self.table = Some(table);
        }
        Ok(())
    }
}

/// The dict a merge makes has the keys of every source: check them together.
pub fn check_merge(
    sources: &[Bound<'_, PyDict>],
    own: &Bound<'_, PyDict>,
    cap: usize,
    at: usize,
) -> R<()> {
    let mut keys = Keys::default();
    let seen = PyDict::new(own.py());
    for source in sources.iter().chain([own]) {
        for (k, _) in source.iter() {
            keys.admit(&seen, &k, cap, at)?;
            seen.set_item(&k, true)?;
        }
    }
    Ok(())
}

/// A `!!set`, `!!omap` or `!!pairs` node becomes, or may be made into, a set or a dict.
pub fn check_tagged(tag: &str, value: &Bound<'_, PyAny>, cap: usize, at: usize) -> R<()> {
    if !matches!(
        tag,
        "tag:yaml.org,2002:set" | "tag:yaml.org,2002:omap" | "tag:yaml.org,2002:pairs"
    ) {
        return Ok(());
    }
    let py = value.py();
    let collides = py
        .import("oneyaml._hashes")?
        .call_method1("tagged_collides", (tag, value, cap))?;
    if collides.extract::<bool>()? {
        return Err(over(at));
    }
    Ok(())
}
