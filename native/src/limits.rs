//! The limits a Python `Limits` object hands over.

use oneyaml::{Limits, Settings};
use pyo3::prelude::*;
use pyo3::sync::PyOnceLock;

static DEFAULT_OBJECT: PyOnceLock<Py<PyAny>> = PyOnceLock::new();

/// Limits as the binding enforces them. A bound of `usize::MAX` means "none".
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Lim {
    pub depth: usize,
    pub nodes_factor: usize,
    pub nodes_floor: usize,
    pub bytes_factor: usize,
    pub bytes_floor: usize,
    pub input: usize,
    pub scalar: usize,
    pub documents: usize,
    pub digits: usize,
    /// `Limits.key_collisions`; `usize::MAX` for no bound.
    pub collisions: usize,
    /// Alias budgets hold for a whole stream as well as for each document.
    pub alias_per_stream: bool,
}

fn size(v: u64) -> usize {
    usize::try_from(v).unwrap_or(usize::MAX)
}

impl Lim {
    /// The defaults of `oneyaml.Limits()`.
    pub const DEFAULT: Lim = Lim {
        depth: 10_000,
        nodes_factor: 10,
        nodes_floor: 1_000_000,
        bytes_factor: 10,
        bytes_floor: 64 * 1024 * 1024,
        input: usize::MAX,
        scalar: usize::MAX,
        documents: usize::MAX,
        digits: 4300,
        collisions: usize::MAX,
        alias_per_stream: false,
    };

    /// The `Limits()` object that stands for the defaults, once the package has registered it.
    /// A call with that very object skips reading its fields: a small document is parsed in
    /// about a microsecond, and reading nine integers out of an object was a tenth of that.
    ///
    /// Only one object is ever held. `Limits` refuses attribute assignment, so its values are
    /// fixed once it is built; code that goes round that with `object.__setattr__` is outside
    /// what the class promises, and a load with the registered object would not see the change.
    ///
    /// The registration is per process, not per interpreter: the first interpreter to import the
    /// module registers its object, and a later interpreter's default object is simply read
    /// field by field as any other limits are. That is slower, never wrong.
    pub fn register_default(limits: &Bound<'_, PyAny>) -> PyResult<bool> {
        // Registered only if it really holds the defaults this build assumes.
        if Lim::from_py(limits)? != Lim::DEFAULT {
            return Ok(false);
        }
        let py = limits.py();
        Ok(DEFAULT_OBJECT
            .get_or_init(py, || limits.clone().unbind())
            .is(limits))
    }

    /// Like `from_py`, with the registered default object recognised by identity.
    #[inline]
    pub fn of(limits: &Bound<'_, PyAny>) -> PyResult<Self> {
        if let Some(d) = DEFAULT_OBJECT.get(limits.py())
            && d.as_ptr() == limits.as_ptr()
        {
            return Ok(Lim::DEFAULT);
        }
        Lim::from_py(limits)
    }

    /// Read the tuple a `Limits` object keeps in `_native`.
    pub fn from_py(limits: &Bound<'_, PyAny>) -> PyResult<Self> {
        let t: (u64, u64, u64, u64, u64, u64, u64, u64, u64) =
            limits.getattr("_native")?.extract()?;
        let collisions: Option<u64> = limits.getattr("key_collisions")?.extract()?;
        Ok(Lim {
            collisions: collisions.map_or(usize::MAX, size),
            alias_per_stream: limits.getattr("alias_per_stream")?.extract()?,
            depth: size(t.0),
            nodes_factor: size(t.1),
            nodes_floor: size(t.2),
            bytes_factor: size(t.3),
            bytes_floor: size(t.4),
            input: size(t.5),
            scalar: size(t.6),
            documents: size(t.7),
            digits: size(t.8),
        })
    }

    /// The engine settings: Core schema, strict duplicate keys, our bounds for the parser.
    pub fn settings(&self) -> Settings {
        Settings::new().limits(
            Limits::new()
                .max_depth(self.depth)
                .max_document_size(self.input)
                .max_scalar_len(self.scalar)
                .max_documents(self.documents)
                .alias_budget_ratio(self.nodes_factor, self.nodes_floor)
                .alias_byte_budget_ratio(self.bytes_factor, self.bytes_floor),
        )
    }

    /// Nodes an alias expansion may copy in a document of `own` nodes.
    pub fn node_budget(&self, own: usize) -> usize {
        self.nodes_factor.saturating_mul(own).max(self.nodes_floor)
    }

    /// Bytes an alias expansion may copy once `read` bytes of the document are read.
    pub fn byte_budget(&self, read: usize) -> usize {
        self.bytes_factor.saturating_mul(read).max(self.bytes_floor)
    }
}

/// What aliases, and the tags beside them, have been charged over a whole stream. Sharing keeps a
/// load small, but a call that returns every document hands all of it over at once, so under
/// `alias_per_stream` the alias budgets hold for the stream as well as for each document.
#[derive(Clone, Copy, Default)]
pub struct StreamSpent {
    /// Nodes of the documents before the current one.
    pub past_nodes: usize,
    /// What aliases would copy, in nodes and in bytes (bytes include `%TAG` prefixes).
    pub nodes: usize,
    pub bytes: usize,
}

impl StreamSpent {
    /// Whether the nodes are past the budget, `own` being those of the current document so far.
    pub fn too_many_nodes(&self, lim: &Lim, own: usize) -> bool {
        self.nodes > lim.node_budget(self.past_nodes.saturating_add(own))
    }

    /// Whether the bytes are past the budget, `read` being those of the stream read so far.
    pub fn too_many_bytes(&self, lim: &Lim, read: usize) -> bool {
        self.bytes > lim.byte_budget(read)
    }
}

/// The refusal when the documents of a stream run out of their common alias budget. The pure
/// backend has the same words.
pub fn shared_budget_message(field: &str) -> String {
    format!(
        "the documents of the stream share one alias budget and together go past it: raise \
         {field} with Limits.replace(...), or set alias_per_stream=False for a budget per document"
    )
}

/// A mapping with no more keys than this that are not strings cannot cost much.
pub const FREE_KEYS: usize = 256;
/// The bound is an average over the keys, taken over at least this many.
const OVER_KEYS: usize = 1024;

pub const COLLIDING: &str =
    "a mapping has too many keys that collide in a hash table (Limits.key_collisions)";

/// The slots CPython's `dict` probes while keys with these hashes are inserted, without the
/// keys themselves. Strings hash differently in every process; numbers do not, so a document
/// can hold keys chosen to collide, and building its dict then takes quadratic time. This is
/// the same walk as `oneyaml._hashes.colliding_key`, so both backends refuse the same input.
pub struct KeyTable {
    cap: usize,
    hashes: Vec<usize>,
    table: Vec<bool>,
    usable: usize,
    passed: usize,
    others: usize,
}

impl KeyTable {
    pub fn new(cap: usize) -> Self {
        KeyTable {
            cap,
            hashes: Vec::new(),
            table: vec![false; 8],
            usable: 5,
            passed: 0,
            others: 0,
        }
    }

    /// Take the next distinct key; false when probing has gone past the bound.
    pub fn add(&mut self, hash: isize, is_str: bool) -> bool {
        let hash = usize::from_ne_bytes(hash.to_ne_bytes());
        self.others += usize::from(!is_str);
        let count = self.hashes.len() + 1;
        let most = self.cap.saturating_mul(count.max(OVER_KEYS));
        self.hashes.push(hash);
        let mut from = count - 1;
        if count > self.usable {
            // The dict grows, and every key is placed again.
            let size = self.table.len() * 2;
            self.usable = size * 2 / 3;
            self.table.clear();
            self.table.resize(size, false);
            from = 0;
        }
        let mask = self.table.len() - 1;
        for &x in &self.hashes[from..] {
            let mut i = x & mask;
            let mut perturb = x;
            while self.table[i] {
                self.passed = self.passed.saturating_add(1);
                if self.passed > most && self.others > FREE_KEYS {
                    return false;
                }
                perturb >>= 5;
                i = i.wrapping_mul(5).wrapping_add(perturb).wrapping_add(1) & mask;
            }
            self.table[i] = true;
        }
        true
    }
}
