"""Runs of like operations of a patch, made with one change of the text and the row table.

A single edit moves every row and character that follows it, so a long patch on a large document
would cost the product of the two. A run of removals from one block collection, or of appends to
one sequence, is worked out against the unchanged document and put in place at once.

Only the plain shapes are taken, where one operation cannot change what the next one writes. At
the first that is not, the run ends, and that operation is made by itself as any other, with its
own refusals. What a run writes is byte for byte what its operations write one by one.
"""

from __future__ import annotations

import re
from collections import deque
from types import SimpleNamespace
from typing import Any

from . import _edit as E
from . import _write as W
from ._tree import K_ALIAS, K_MAP, K_SCALAR, K_SEQ, Doc

_ONE_BREAK = re.compile(r"[ \t]*(?:\r\n|\r|\n)").fullmatch
_TWICE = ()


# ---- removals ---------------------------------------------------------------------------------


def _one_line(doc: Doc, r: int) -> bool:
    """A plain or quoted scalar that is there in the text and that no alias can name."""
    return (
        doc.kind[r] == K_SCALAR
        and doc.sty[r] in (":", "'", '"')
        and doc.anc[r] is None
        and doc.st[r] < doc.en[r]
    )


def _whole_line(doc: Doc, s: int, prev: int, k: int, v: int, after: int) -> tuple[int, int] | None:
    """The line of the entry that starts at ``s`` (rows ``k`` to ``v``), when removing the entry
    is removing that line and nothing else: it stands alone on it, between the line on which the
    entry before it ends (row ``prev``) and the one on which the next starts (at ``after``),
    with no comment or blank line that could belong to either."""
    if not (_one_line(doc, prev) and _one_line(doc, k) and _one_line(doc, v)):
        return None
    text = doc.text
    ls = E.line_start(text, s)
    le = E.line_end(text, s)
    end = doc.en[v]
    before = doc.en[prev]
    if end > le or text[end:le].strip(" \t") or not E.only_blanks_before(text, s):
        return None
    if not _ONE_BREAK(text, before, ls):
        return None
    if text[E.line_start(text, before - 1) : before].lstrip(" \t").startswith("#"):
        return None  # the end of a quoted scalar that looks like a comment line
    nxt = E.next_line(text, le)
    if after - nxt != s - ls or text[nxt:after].strip(" \t"):
        return None
    return ls, nxt


def _named(doc: Doc, p: int, names: set) -> dict | None:
    """For each of ``names`` that is a key of mapping ``p``: the value row before the entry
    (-1 for the first), its key row and its value row, or ``_TWICE``. None when a key is an alias,
    which reads under the text of what it names."""
    kind = doc.kind
    sz = doc.sz
    val = doc.val
    found: dict = {}
    prev = -1
    j = p + 1
    end = p + sz[p]
    while j < end:
        v = j + sz[j]
        if kind[j] == K_SCALAR:
            text = val[j]
            if text in names:
                found[text] = _TWICE if text in found else (prev, j, v)
        elif kind[j] == K_ALIAS:
            return None
        prev = v
        j = v + sz[v]
    return found


def remove_run(doc: Doc, loc: E.Loc, names: list, missing_ok: bool) -> tuple[int, bool]:
    """Remove the members ``names`` (keys, or index tokens) of the block collection at ``loc``,
    in order, as far as each is a line of its own. With ``missing_ok`` a key that is not there
    is passed over. Returns how many names are dealt with and whether the text changed."""
    p = loc.row
    kind = doc.kind[p]
    if loc.alias or kind not in (K_MAP, K_SEQ) or doc.sty[p] != "b":
        return 0, False
    end = p + doc.sz[p]
    if kind == K_MAP:
        found = _named(doc, p, set(names))
        if found is None:
            return 0, False
    else:
        kids = E.items(doc, p)
        alive = list(range(len(kids)))  # the items still there, by where they were
    cuts: list[tuple[int, int, int, int]] = []
    done = 0
    for name in names:
        if kind == K_MAP:
            entry = found.get(name)
            if entry is None:
                if not missing_ok:
                    break
                done += 1
                continue
            if entry is _TWICE:
                break
            prev, k, v = entry
            if prev < 0 or v + 1 >= end:
                break
            line = _whole_line(doc, E.entry_start(doc, k), prev, k, v, E.entry_start(doc, v + 1))
            if line is None:
                break
            del found[name]
            cuts.append((*line, k, v + 1))
        else:
            i = E.parse_index(name)
            # The first and the last item move the ends of the collections around them.
            if not 0 < i < len(alive) - 1:
                break
            at = alive[i]
            r = kids[at]
            prev = kids[at - 1]
            after = E.dash_of(doc, p, at + 1, doc.en[r])
            line = _whole_line(doc, E.dash_of(doc, p, at, doc.en[prev]), prev, r, r, after)
            if line is None:
                break
            del alive[i]
            cuts.append((*line, r, r + 1))
        done += 1
    if cuts:
        cuts.sort()
        _cut(doc, cuts, [*loc.anc, p])
    return done, bool(cuts)


def _cut(doc: Doc, cuts: list[tuple[int, int, int, int]], anc: list[int]) -> None:
    """Take out the texts ``a:b`` and the rows ``lo:hi`` of every cut ``(a, b, lo, hi)``, in
    document order, all of them inside the collections ``anc``."""
    text = doc.text
    kept = []  # (first row, row after the last, how far their offsets move back)
    parts = []
    at = row = chars = rows = 0
    for a, b, lo, hi in cuts:
        if doc.bounds is not None:
            doc.bounds.splice(text, a, b, "", None, anc)
        parts.append(text[at:a])
        kept.append((row, lo, chars))
        chars += b - a
        rows += hi - lo
        at, row = b, hi
    parts.append(text[at:])
    kept.append((row, len(doc.kind), chars))
    doc.text = "".join(parts)
    for name in ("ps", "st", "en"):
        old = getattr(doc, name)
        new: list[int] = []
        for i, j, delta in kept:
            new += [x - delta for x in old[i:j]] if delta else old[i:j]
        setattr(doc, name, new)
    for name in ("kind", "sz", "sty", "anc", "tag", "val"):
        old = getattr(doc, name)
        new = []
        for i, j, _ in kept:
            new += old[i:j]
        setattr(doc, name, new)
    for r in anc:
        doc.sz[r] -= rows
        doc.en[r] -= chars
    doc.amap = None
    doc.exp = None
    doc.memo = None


# ---- appends ----------------------------------------------------------------------------------


class Appends:
    """Items appended one after the other to the sequence at ``loc``: ``add`` writes each,
    ``close`` puts them into the document."""

    @classmethod
    def open(cls, doc: Doc, loc: E.Loc) -> Appends | None:
        """None when appends to this node are not the plain kind."""
        p = loc.row
        if loc.alias or doc.kind[p] != K_SEQ or doc.sty[p] not in ("f", "b") or E.open_end(doc):
            return None
        self = cls()
        self.doc = doc
        self.anc = [*loc.anc, p]
        self.flow = doc.sty[p] == "f"
        kids = E.items(doc, p)
        # What the quoting of a new string is taken from: the items nearest the end.
        self.near = deque(
            ((doc.kind[c], doc.tag[c], doc.sty[c], doc.val[c]) for c in kids),
            maxlen=E.SIBLINGS_LOOKED_AT,
        )
        self.parts: list[str] = []
        self.rows = Doc("")
        self.length = 0
        self.row = p + doc.sz[p]
        text = doc.text
        if self.flow:
            if kids:
                self.at = doc.en[kids[-1]]
                self.sep = " , " if E._bare_mark(doc, kids[-1], False) else ", "
            else:
                self.at = doc.st[p] + 1
                self.sep = ""
            return self
        last = kids[-1]
        self.column = E.col(text, doc.st[p])
        self.lay = E.make_layout(doc, p, self.anc, None)
        pos = self.at = E.entry_end(doc, last, last, self.column, True)
        # The new lines must be all that changes: nothing after them may be taken for theirs.
        after = text[pos : E.line_end(text, pos)].lstrip(" \t")
        if text[pos - 1] not in "\r\n" or (pos < len(text) and (not after or after[0] == "#")):
            return None
        return self

    def add(self, value: Any) -> bool:
        """Write one more item; False, with nothing done, when it has to be made by itself."""
        doc = self.doc
        hint = None
        collection = W.is_collection(value)
        if self.near and not (self.flow and collection):
            kind, tag, sty, val = zip(*reversed(self.near), strict=True)
            view = SimpleNamespace(kind=kind, tag=tag, sty=sty, val=val)
            hint = E._quotes(view, range(len(kind)), self.flow, False)
        at = self.at + self.length
        if self.flow:
            item = W.flow_text(value, hint, doc.bounds)
            if doc.bounds is not None:
                doc.bounds.fits(item, "")
            new = self.sep + item
            rows = E.drop_first_row(E.snippet_rows("[" + item + "]", 0, at + len(self.sep) - 1))
        else:
            if collection:
                return False
            lay = self.lay
            lay.hint = hint
            snippet, fol = E.new_block(doc, [value], self.column, lay, False, self.at, 1)
            if "\n" in snippet or "\r" in snippet:
                return False
            new = snippet + lay.nl
            rows = E.drop_first_row(E.snippet_rows(snippet, 0, at, fol, lay.nl))
        if doc.bounds is not None:
            doc.bounds.splice(doc.text, self.at, self.at, new, rows, self.anc)
        for name in ("kind", "ps", "st", "en", "sz", "sty", "anc", "tag", "val"):
            getattr(self.rows, name).extend(getattr(rows, name))
        self.near.append((rows.kind[0], rows.tag[0], rows.sty[0], rows.val[0]))
        self.parts.append(new)
        self.length += len(new)
        self.sep = ", "
        return True

    def close(self) -> bool:
        """Put the items in; whether there were any."""
        if not self.parts:
            return False
        doc = self.doc
        p = self.anc[-1]
        # A block sequence ends where its last item does; items of one are scalars here.
        ends = None if self.flow else (doc.en[p], self.rows.en[-1])
        bounds, doc.bounds = doc.bounds, None  # each item has been held to them already
        try:
            new = "".join(self.parts)
            E.splice(doc, self.at, self.at, new, self.row, self.row, self.rows, self.anc, ends)
        finally:
            doc.bounds = bounds
        return True
