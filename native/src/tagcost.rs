//! What `%TAG` prefixes add to the tags of a stream, held to the alias byte budget.
//!
//! A prefix is written once and repeated in the text of every tag that uses its handle, so a
//! short input can name far more text than it holds. Each use is charged the prefix's length,
//! decoded, before the tag is resolved.
//!
//! A budget that grows with the input is that of the text read up to the end of the tag itself:
//! not of the node it is on, whose end each reader would have to work out alike.
//!
//! `TagMeter` holds the tags to two budgets: that of their own document, and that of everything
//! read of the stream so far, since a call that returns a whole stream keeps every document's
//! tags. Whoever builds the values charges aliases to the count of their document as well.

use std::collections::HashMap;

use oneyaml::Settings;
use oneyaml_syntax::event::{Event, EventKind, Sourced, TagKey};

use crate::limits::Lim;
use crate::ops::Failure;

const MESSAGE: &str = "the expanded %TAG prefixes exceed the byte limit";

/// What one tag costs.
#[derive(Clone, Copy)]
pub struct Charge {
    /// Charged as the tag is read: its length written out, for a tag under a `%TAG` handle,
    /// and nothing for any other.
    pub len: usize,
    /// What it adds to the cost of its node, which an alias is charged (see `tag_cost`).
    pub cost: usize,
    /// Where the tag starts and ends, as byte offsets into the text: the document has been read
    /// that far when the tag is counted.
    pub at: usize,
    pub end: usize,
}

/// The length of a part of a tag as the tag holds it: escaped ASCII decoded, but for `%`.
fn held_bytes(part: &str) -> usize {
    let mut n = part.len();
    let mut rest = part.as_bytes();
    while let Some(i) = rest.iter().position(|&b| b == b'%') {
        if let Some(&[a, b]) = rest.get(i + 1..i + 3)
            && matches!(a, b'0'..=b'7')
            && b.is_ascii_hexdigit()
            && (a, b) != (b'2', b'5')
        {
            n -= 2;
        }
        rest = &rest[i + 1..];
    }
    n
}

/// What a tag written `handle` + `suffix` adds to the cost of its node: the most text any call
/// hands out for it, which is its length written out or as written, whichever is longer. A
/// verbatim tag (no handle) has only the first. `prefix` is the length of the prefix a
/// directive gives the handle. The first figure returned is the length written out.
///
pub fn tag_cost(
    handle: &str,
    suffix: &str,
    prefix: Option<usize>,
    as_written: usize,
) -> (usize, usize) {
    if handle == "!" && suffix.is_empty() {
        return (0, 0); // "!" alone is no tag that could be handed out
    }
    let default = match handle {
        "!!" => "tag:yaml.org,2002:".len(),
        "!" => 1,
        _ => 0,
    };
    let written = prefix.unwrap_or(default).saturating_add(held_bytes(suffix));
    let as_written = if handle.is_empty() { 0 } else { as_written };
    (written, written.max(as_written))
}

/// The bytes a node costs, apart from the nodes below it: the text of its value (none for a
/// collection), its tag (see `tag_cost`) and its anchor name. An alias is charged the cost of
/// its target and of everything below that.
pub fn node_cost(value: usize, tag: usize, anchor: Option<&str>) -> usize {
    value
        .saturating_add(tag)
        .saturating_add(anchor.map_or(0, str::len))
}

/// The running count for the events of one stream.
#[derive(Default)]
pub struct TagMeter<'s> {
    /// A directive has been read. Without one nothing is charged as it is read.
    declared: bool,
    /// The length of each directive's prefix, worked out once.
    prefixes: HashMap<TagKey<'s>, usize>,
    spent: usize,
    doc_start: usize,
    /// The same over the whole stream; never starts over.
    total: usize,
}

impl<'s> TagMeter<'s> {
    /// A directive was read: from here on tags are charged as they are read.
    pub fn declare(&mut self) {
        self.declared = true;
    }

    /// Count the next event; `Some` for a tagged node. The refusal is for a tag whose own
    /// document or whose stream has no room for it; the text of such a tag must not be built.
    #[inline(always)]
    pub fn event(
        &mut self,
        ev: &Sourced<'s, Event<'s>>,
        lim: &Lim,
    ) -> Result<Option<Charge>, Box<Failure>> {
        match ev.kind() {
            EventKind::Scalar { .. }
            | EventKind::MappingStart { .. }
            | EventKind::SequenceStart { .. }
                if ev.properties().is_some_and(|p| p.tag.is_some()) =>
            {
                self.tag(ev, lim)
            }
            EventKind::Directive(_) => {
                self.declared = true;
                Ok(None)
            }
            EventKind::DocumentStart { .. } if self.declared => {
                self.spent = 0;
                self.doc_start = ev.span().start;
                Ok(None)
            }
            _ => Ok(None),
        }
    }

    #[inline(never)]
    fn tag(
        &mut self,
        ev: &Sourced<'s, Event<'s>>,
        lim: &Lim,
    ) -> Result<Option<Charge>, Box<Failure>> {
        let Some(src) = ev.tag_source() else {
            return Ok(None);
        };
        let prefix = match src.prefix_key() {
            Some(key) if !src.suffix.is_empty() => Some(
                *self
                    .prefixes
                    .entry(key)
                    .or_insert_with(|| crate::hook::prefix_len(&src)),
            ),
            _ => None,
        };
        let (start, end) = (src.span.start, src.span.end);
        let (written, cost) = tag_cost(src.handle, src.suffix, prefix, end - start);
        let charge = Charge {
            len: if prefix.is_some() { written } else { 0 },
            cost,
            at: start,
            end,
        };
        if prefix.is_some() {
            self.spent = self.spent.saturating_add(written);
            self.total = self.total.saturating_add(written);
            if self.spent > lim.byte_budget(end.saturating_sub(self.doc_start))
                || self.total > lim.byte_budget(end)
            {
                // Nothing after a refusal is to be built, in this document or a later one.
                self.total = usize::MAX;
                return Err(refusal(start));
            }
        }
        Ok(Some(charge))
    }
}

pub fn refusal(at: usize) -> Box<Failure> {
    Box::new(Failure {
        category: "limit",
        message: MESSAGE.into(),
        at,
    })
}

/// For each document of a lossless stream, the length of the prefix of each declared handle it
/// uses: reading it builds its tags again, and is charged for them, beside what aliases cost.
pub type HandleCosts = Vec<Option<HashMap<String, usize>>>;

/// Whether `bytes`, UTF-8 text, may declare a `%TAG` handle: a directive is at the start of a
/// line, or of the stream, or after a byte order mark. For a lossless parse, which has to look
/// before there are events; most texts hold no `%` at all.
pub fn may_declare(bytes: &[u8]) -> bool {
    let mut from = 0;
    while let Some(n) = bytes.get(from..).and_then(|rest| find_byte(rest, b'%')) {
        let at = from + n;
        let previous = at.checked_sub(1).and_then(|i| bytes.get(i));
        let after = bytes.get(at + 1..).unwrap_or_default();
        if matches!(previous, None | Some(b'\n' | b'\r' | 0xBF)) && after.starts_with(b"TAG") {
            return true;
        }
        from = at + 1;
    }
    false
}

/// Where the first `wanted` byte is. A block at a time, which the compiler turns into vector
/// compares: every load and every lossless parse pays for one such search, and most texts hold
/// no byte that is looked for.
pub fn find_byte(bytes: &[u8], wanted: u8) -> Option<usize> {
    const BLOCK: usize = 64;
    // Blocks of a fixed length: that is what lets the compiler compare them with vectors.
    let holds = |block: &&[u8]| block.iter().fold(0, |any, &b| any | u8::from(b == wanted)) != 0;
    let found = bytes.chunks_exact(BLOCK).position(|block| holds(&block));
    let from = found.map_or(bytes.len() - bytes.len() % BLOCK, |number| number * BLOCK);
    Some(from + bytes.get(from..)?.iter().position(|&b| b == wanted)?)
}

/// Look over the tags of `text` without building any. The refusal is the one a load gives for
/// the tags alone. A syntax error ends the look: the parser that follows reports it.
pub fn scan(text: &str, settings: &Settings, lim: &Lim) -> (HandleCosts, Option<Box<Failure>>) {
    let mut meter = TagMeter::default();
    let mut costs = HandleCosts::new();
    let mut handles: HashMap<String, usize> = HashMap::new();
    for ev in oneyaml_syntax::events_with(text, settings) {
        if ev.is_error() {
            break;
        }
        if matches!(ev.kind(), EventKind::DocumentEnd { .. }) {
            let used = std::mem::take(&mut handles);
            costs.push((!used.is_empty()).then_some(used));
        }
        match meter.event(&ev, lim) {
            Ok(Some(c)) => {
                if c.len > 0
                    && let Some(src) = ev.tag_source()
                    && !handles.contains_key(src.handle)
                    && let Some(key) = src.prefix_key()
                    && let Some(&prefix) = meter.prefixes.get(&key)
                {
                    handles.insert(src.handle.to_string(), prefix);
                }
            }
            Ok(None) => {}
            Err(f) => return (costs, Some(f)),
        }
    }
    (costs, None)
}

/// The tag among the properties that begin `text`, a node's source, as written.
pub fn tag_token(mut text: &str) -> Option<&str> {
    loop {
        text = text.trim_start_matches([' ', '\t', '\r', '\n']);
        match text.as_bytes().first()? {
            b'&' => text = &text[text.find([' ', '\t', '\r', '\n'])?..],
            b'#' => text = &text[text.find(['\r', '\n'])?..],
            b'!' => break,
            _ => return None,
        }
    }
    let end = if text.starts_with("!<") {
        text.find('>').map(|i| i + 1)
    } else {
        text.find([' ', '\t', '\r', '\n', ',', '[', ']', '{', '}'])
    };
    Some(&text[..end.unwrap_or(text.len())])
}

/// The handle and the suffix of a tag as written; no handle for a verbatim tag.
pub fn split_tag(token: &str) -> (&str, &str) {
    if let Some(uri) = token.strip_prefix("!<") {
        return ("", uri.strip_suffix('>').unwrap_or(uri));
    }
    let cut = token
        .get(1..)
        .and_then(|t| t.find('!'))
        .map_or(1, |i| i + 2);
    token.split_at(cut.min(token.len()))
}
