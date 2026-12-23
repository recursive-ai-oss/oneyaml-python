"""Writing comments: the lines above an entry and the comment at the end of its line.

A comment edit changes comment text only, then reads the document again: the data must be what
it was and the entry must own the new comment, else nothing changes.
"""

from __future__ import annotations

from typing import Any

from . import _edit as E
from ._tree import K_ALIAS, K_MAP, K_SCALAR, K_SEQ, Doc


def entry_start(doc: Doc, loc: E.Loc) -> int:
    """Where the entry or item at ``loc`` starts: its key, its dash, or the node."""
    r = loc.row
    if loc.key >= 0:
        return E.entry_start(doc, loc.key)
    start = doc.st[r] if doc.kind[r] == K_ALIAS else doc.ps[r]
    p = loc.parent
    if p >= 0 and doc.kind[p] == K_SEQ and doc.sty[p] == "b":
        return E.dash_of(doc, p, loc.index, loc.prev_end)
    return start


def _refuse(why: str) -> Exception:
    return E.refuse("other", why)


def above_edit(doc: Doc, start: int, old: list[int], lines: list[str]) -> str:
    """The text with the comment lines at the line starts ``old`` replaced by ``lines``, written
    above the entry at ``start``."""
    text = doc.text
    here = E.line_start(text, start)
    if lines:
        if not E.only_blanks_before(text, start):
            raise _refuse("a comment above an entry that does not start its line")
        nl = E.doc_break(doc, start)
        pad = text[here:start].lstrip("\ufeff")
        new = "".join(pad + line + nl for line in lines)
        here += len(text[here:start]) - len(pad)
    else:
        new = ""
    out = text[:here] + new + text[here:]
    for at in sorted(old, reverse=True):
        out = out[:at] + out[E.next_line(out, E.line_end(out, at)) :]
    return out


def _trim(text: str, pos: int) -> int:
    while pos > 0 and text[pos - 1] in " \t":
        pos -= 1
    return pos


def _new_place(doc: Doc, loc: E.Loc, start: int) -> int:
    """Where a comment the entry does not have yet goes."""
    text = doc.text
    r = loc.row
    k = doc.kind[r]
    first = E.line_end(text, start)
    st = doc.st[r]
    if st > first:  # the value starts below: the comment goes on the entry's first line
        return _trim(text, first)
    if k in (K_MAP, K_SEQ) and doc.sty[r] == "b":
        raise _refuse("no line of the entry ends with its own content (a same-line comment)")
    if k == K_SCALAR and doc.sty[r] in "|>":
        raise _refuse("a same-line comment on a block scalar's header line")
    if k == K_SCALAR and st == doc.en[r] and doc.ps[r] == st:  # an empty value
        return _trim(text, E.line_end(text, st))
    end = doc.en[r]
    rest = text[end : E.line_end(text, end)]
    if rest.strip(" \t") == ",":
        return end + rest.index(",") + 1
    if rest.strip(" \t"):
        raise _refuse("no line of the entry ends with its own content (a same-line comment)")
    return end


def eol_edit(doc: Doc, loc: E.Loc, start: int, old: list[int], raw: str | None) -> str:
    """The text with the entry's same-line comments (at the offsets ``old``) replaced by
    ``raw``: the first one in its place, or a new one; None removes them."""
    text = doc.text
    edits: list[tuple[int, int, str]] = []
    if raw is not None:
        if old:
            edits.append((old[0], E.line_end(text, old[0]), raw))
            old = old[1:]
        else:
            at = _new_place(doc, loc, start)
            edits.append((at, _blank_end(text, at), " " + raw))
    for at in old:
        edits.append((_trim(text, at), E.line_end(text, at), ""))
    for a, b, new in sorted(edits, reverse=True):
        text = text[:a] + new + text[b:]
    return text


def _blank_end(text: str, pos: int) -> int:
    end = E.line_end(text, pos)
    return end if not text[pos:end].strip(" \t") else pos


def adopt(doc: Doc, fresh: Doc) -> None:
    """Take over the rows and text of ``fresh``, a new reading of the edited document."""
    for name in ("text", "kind", "ps", "st", "en", "sz", "sty", "anc", "tag", "val"):
        setattr(doc, name, getattr(fresh, name))
    doc.amap = None
    doc.exp = None
    doc.memo = None


def same_data(a: Doc, b: Any) -> bool:
    """Whether two row tables hold the same nodes."""
    return (
        a.kind == b.kind and a.sz == b.sz and a.anc == b.anc and a.tag == b.tag and a.val == b.val
    )
