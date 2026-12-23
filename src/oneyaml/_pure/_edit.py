"""Edits to a lossless document: set a value, insert a member, remove a member.

An edit changes the text of one place and nothing else, then repairs the row table around it:
the rows of the edited node are replaced, the offsets behind it shift and the ancestors' spans are
fixed. The new text copies the document: its line break, indentation, quote style and the way its
sibling collections are laid out.

Every function checks everything it needs before it changes anything, so a refused edit leaves
the document as it was.
"""

from __future__ import annotations

import re
import sys
from collections import deque
from typing import Any

from .._styles import StyledStr
from .._types import Tagged
from . import _tree as T
from . import _write as W
from ._parser import parse_events
from ._tree import K_ALIAS, K_MAP, K_SCALAR, K_SEQ, Doc

_BRK = re.compile(r"\r\n|\r|\n")
_YAML = "tag:yaml.org,2002:"
_SKIP_B = T._SKIP_B
_COMMENT = re.compile(r"([ \t]*)(#[^\r\n]*)").match
_HEADER = re.compile(r"[|>](?:([1-9])([+-]?)|([+-]?)([1-9])?)").match
_CORE_SCALAR_TAGS = {
    _YAML + t: t for t in ("str", "int", "float", "bool", "null", "binary", "map", "seq")
}


class Refusal(Exception):
    """An edit that cannot be made. It is not the library's error: building that one can run the
    caller's code (a finalizer, say), which may edit the document, so it is built only after the
    document has been put back."""

    def __init__(self, message: str, category: str) -> None:
        super().__init__(message)
        self.message = message
        self.category = category
        self.index: int | None = None  # the patch operation that was refused


def refuse(category: str, message: str) -> Refusal:
    return Refusal(message, category)


class ThroughAlias(Exception):
    """A path went through an alias where it may not (the handle turns it into the error)."""


# ---- text helpers ---------------------------------------------------------------------------


def line_start(text: str, pos: int) -> int:
    # "\r" is looked for on the last line only: most texts have none, and the search would go
    # back to the start of them.
    nl = text.rfind("\n", 0, pos)
    return max(nl, text.rfind("\r", nl + 1, pos)) + 1


def line_end(text: str, pos: int) -> int:
    m = _BRK.search(text, pos)
    return m.start() if m else len(text)


def next_line(text: str, pos: int) -> int:
    m = _BRK.search(text, pos)
    return m.end() if m else len(text)


def prev_line(text: str, ls: int) -> int:
    j = ls - 1
    if j > 0 and text[j] == "\n" and text[j - 1] == "\r":
        j -= 1
    return line_start(text, j)


def col(text: str, pos: int) -> int:
    ls = line_start(text, pos)
    c = pos - ls
    if c and text[ls] == "\ufeff":
        c -= 1
    return c


def only_blanks_before(text: str, pos: int) -> bool:
    ls = line_start(text, pos)
    return text[ls:pos].strip(" \t\ufeff") == ""


def following_breaks(text: str, pos: int) -> int:
    """How many line breaks follow ``pos`` back to back: the end of its line and the blank lines
    after it. A keep scalar's value counts them, so new text that ends with one needs to know."""
    k = line_end(text, pos)
    if text[pos:k].strip(" \t") != "":
        return 0
    if k >= len(text):
        return int(k > pos == line_start(text, pos))
    j = next_line(text, k)
    n = 1
    while j < len(text):
        k = line_end(text, j)
        # A last line of blanks counts without a break of its own: a keep scalar reads one.
        if (k < len(text) or k > j) and text[j:k].strip(" \t") == "":
            n += 1
            j = next_line(text, k)
        else:
            break
    return n


def comment_after(text: str, pos: int) -> int | None:
    """The indentation of the comment line that comes next after ``pos`` (past the rest of its
    line and blank lines), or None when something else comes."""
    j = next_line(text, pos) if text[pos : line_end(text, pos)].strip(" \t") == "" else pos
    while j < len(text):
        k = line_end(text, j)
        line = text[j:k]
        s = line.lstrip(" \t")
        if s:
            return len(line) - len(s) if s[0] == "#" else None
        j = next_line(text, k)
    return None


def swallows_from(text: str, pos: int) -> int:
    """The least indentation at which block scalar content ending before ``pos`` would leave
    what follows alone: a line of blanks longer than the content indent is content. That is one
    less than the longest such line among the blank lines that follow, -1 when there is none."""
    j = pos if pos == line_start(text, pos) else next_line(text, pos)
    longest = 0
    while j < len(text):
        k = line_end(text, j)
        if text[j:k].strip(" \t") != "":
            break
        longest = max(longest, k - j)
        j = next_line(text, k)
    return longest - 1


def comes_after(text: str, pos: int) -> int | None:
    """``comment_after``, raised to what the blank lines that follow ask for: a block scalar
    written before ``pos`` must be indented deeper than the result."""
    after = comment_after(text, pos)
    blanks = swallows_from(text, pos)
    if blanks < 0:
        return after
    return blanks if after is None else max(after, blanks)


def doc_break(doc: Doc, near: int = 0) -> str:
    m = _BRK.search(doc.text, near) or _BRK.search(doc.text)
    return m.group() if m else "\n"


# ---- locating -------------------------------------------------------------------------------


class Loc:
    """A node found by a path: its row, the key row of its entry, its parent and ancestors."""

    __slots__ = ("alias", "anc", "index", "key", "parent", "prev_end", "row", "tight", "token")

    def __init__(self) -> None:
        self.row = 0
        self.key = -1
        self.parent = -1
        self.anc: list[int] = []
        self.alias = False  # the path went through an alias on the way
        self.index = -1
        self.prev_end = -1
        self.token: str | None = None
        # The node is replaced because its last entry went: the comments that entry owns are
        # dealt with by the removal, so the node itself takes only what its own column owns.
        self.tight = False


def is_index_text(tok: str) -> bool:
    return tok.isascii() and tok.isdigit() and (tok == "0" or tok[0] != "0")


def parse_index(tok: str) -> int:
    if not is_index_text(tok):
        return -1
    # No sequence has this many items; a longer text is not converted (Python refuses past 4,300
    # digits, and the answer is the same: out of range).
    return int(tok) if len(tok) < 19 else _PAST_ANY_END


_PAST_ANY_END = 1 << 62


def locate(
    doc: Doc, tokens: list, view: bool = False, follow: bool = True, from_end: bool = False
) -> Loc:
    """Find the node at ``tokens``.

    Pointer tokens (the default) are the text of a key or an index: a miss is ``patch-path``
    and two keys that read as one text are ``refused-ambiguous``. With ``view`` the tokens are
    those of the lossless handle (see ``_tree.find_entry``) and a miss is a ``KeyError`` or
    ``IndexError``, as for a Python mapping or list. Without ``follow`` an alias met on the
    way down is refused. With ``from_end`` a negative integer counts a sequence from its end."""
    loc = Loc()
    row = 0
    kind = doc.kind
    for tok in tokens:
        r = row
        if kind[r] == K_ALIAS:
            if not follow:
                raise ThroughAlias
            r = T.alias_map(doc)[r]
            loc.alias = True
        k = kind[r]
        if k == K_MAP:
            if view:
                v, kr = T.find_entry(doc, r, tok)
            else:
                v, kr = T.find_member(doc, r, tok)
            if v == -1:
                if view:
                    raise KeyError(_shown(tok))
                raise refuse("patch-path", f"no key {tok!r}")
            if v == -2:
                raise refuse("refused-ambiguous", f"more than one key reads {_shown(tok)!r}")
            loc.anc.append(r)
            loc.parent = r
            loc.key = kr
            loc.index = -1
            row = v
        elif k == K_SEQ:
            i = tok if type(tok) is int else parse_index(tok) if type(tok) is str else -1
            if from_end and type(tok) is int and tok < 0:
                i = T.count_items(doc, r) + tok
            if i < 0:
                if view:
                    if type(tok) is int or (type(tok) is str and is_index_text(tok)):
                        raise IndexError(f"index {_shown(tok)} is out of range")
                    raise KeyError(_shown(tok))
                raise refuse("patch-path", f"{tok!r} is not an index of a sequence")
            c, pe = item_at(doc, r, i)
            if c < 0:
                if view:
                    raise IndexError(
                        f"index {_shown(tok)} is out of range for a sequence of "
                        f"{T.count_items(doc, r)} items"
                    )
                raise refuse("patch-path", f"index {i} is out of range")
            loc.anc.append(r)
            loc.parent = r
            loc.key = -1
            loc.index = i
            loc.prev_end = pe
            row = c
        else:
            if view:
                raise KeyError(f"{_shown(tok)}: the node is a scalar, not a collection")
            raise refuse("patch-path", f"cannot go into a scalar at {tok!r}")
        loc.token = tok
    loc.row = row
    return loc


def _shown(tok: Any) -> str:
    """A token as Python shows a missing key."""
    if isinstance(tok, str):
        return tok
    try:
        return repr(tok)
    except ValueError:  # an integer with too many digits to print
        return f"an integer of {tok.bit_length()} bits"


def item_at(doc: Doc, row: int, index: int) -> tuple[int, int]:
    """The row of the ``index``-th item of a sequence and the end of the item before it."""
    known = T.starts(doc, row, index + 1 if index >= 0 else len(doc.kind))
    n = len(known)
    if 0 <= index < n and known[index] < row + doc.sz[row]:
        return known[index], doc.en[known[index - 1]] if index else doc.st[row]
    return -1, doc.en[known[n - 2]] if n > 1 else doc.st[row]


def members(doc: Doc, row: int) -> list[tuple[int, int]]:
    """``(key row, value row)`` of every entry of a mapping."""
    sz = doc.sz
    out = []
    j = row + 1
    end = row + sz[row]
    while j < end:
        v = j + sz[j]
        out.append((j, v))
        j = v + sz[v]
    return out


def items(doc: Doc, row: int) -> list[int]:
    return T.children(doc, row)


# ---- indicators, entries --------------------------------------------------------------------


def colon_after(doc: Doc, key: int, mcol: int | None = None) -> int:
    """The position of the ``:`` of the entry whose key row is ``key``, or -1 when it has none.
    A ``:`` on a later line belongs to the entry only when it is in the mapping's column."""
    text = doc.text
    q = _SKIP_B(text, doc.en[key]).end()
    if text[q : q + 1] != ":":
        return -1
    if mcol is not None and _BRK.search(text, doc.en[key], q) and col(text, q) != mcol:
        return -1
    return q


def entry_start(doc: Doc, key: int) -> int:
    """Where an entry begins: its ``?`` for an explicit key, which may stand on an earlier line
    than the key, else the key."""
    text = doc.text
    start = doc.ps[key]
    j = start
    while j > 0 and text[j - 1] in " \t":
        j -= 1
    if j > 0 and text[j - 1] == "?" and (j - 1 == 0 or text[j - 2] in " \t\r\n[{,-"):
        return j - 1
    if not only_blanks_before(text, start):
        return start
    a = line_start(text, start)
    while a > 0:
        a = prev_line(text, a)
        line = text[a : line_end(text, a)]
        bare = line.split("#", 1)[0].rstrip(" \t")
        if bare:
            q = a + len(bare) - 1
            mark = bare.endswith("?") and (len(bare) == 1 or bare[-2] in " \t[{,")
            # Not one that ends a plain scalar, as in "a: what ?".
            if mark and not any(
                k == K_SCALAR and st <= q < en
                for k, st, en in zip(doc.kind, doc.st, doc.en, strict=True)
            ):
                return q
            break
    return start


def dash_of(doc: Doc, seq: int, index: int, prev_end: int) -> int:
    if index == 0:
        return doc.st[seq]
    text = doc.text
    q = _SKIP_B(text, prev_end).end()
    return q


def scalar_header(doc: Doc, r: int) -> tuple[str, int | None]:
    """The chomping indicator and indentation indicator of a block scalar's header."""
    m = _HEADER(doc.text, doc.st[r])
    if m is None:
        return "", None
    if m.group(1):
        return m.group(2), int(m.group(1))
    return m.group(3) or "", int(m.group(4)) if m.group(4) else None


def moved_block(doc: Doc, r: int, value: str) -> str:
    """``value``, read from the block scalar at row ``r``, with the text it is written as, for a
    move to keep. ``value`` itself when that text would not read back as it elsewhere."""
    text = doc.text
    st = doc.st[r]
    old = block_content_indent(doc, r)
    chomp = scalar_header(doc, r)[0]
    breaks = len(value) - len(value.rstrip("\n"))
    # A clipped or kept scalar with no final line break ends the text. Where it goes a break
    # follows it, so there it is stripped.
    ended = breaks == 0 and chomp != "-"
    if (old is None and value) or (chomp == "" and breaks > 1):
        return value
    lines = []
    j = next_line(text, st)
    end = scalar_extent(doc, r) if old is not None else j  # no text: the header alone
    while j < end:
        k = line_end(text, j)
        line = text[j:k]
        # A line of spaces shorter than the indentation is an empty line wherever it goes.
        lines.append(line[old:])
        j = next_line(text, k)
    # Blank lines at the end separate the entries, and stay; a kept one is written again from the
    # value, which may find it already there.
    while lines and not lines[-1]:
        lines.pop()
    moved = W.MovedBlock(value)
    moved.style = text[st]
    indicator = text[st + 1 : line_end(text, st)].rstrip(" \t")
    moved.indicator = _strip_chomping(indicator, chomp) if ended else indicator
    moved.lines = lines
    return moved


def _written(doc: Doc, first: int, r: int) -> int:
    """The last row from ``first`` to ``r`` that has text: an empty value with nothing written
    for it, as after a key that stands alone, takes none, so the node before it ends the text.
    ``first`` when there is none after it."""
    while r > first and doc.kind[r] == K_SCALAR and doc.ps[r] == doc.en[r]:
        r -= 1
    return r


def scalar_extent(doc: Doc, r: int) -> int:
    """The end of a scalar row, a keep block scalar's trailing blank lines included."""
    text = doc.text
    e = doc.en[r]
    if doc.sty[r] in "|>" and scalar_header(doc, r)[0] == "+":
        j = next_line(text, e)
        if j == e:
            return e
        while j < len(text):
            k = line_end(text, j)
            if text[j:k].strip(" \t") != "":
                break
            j = next_line(text, k)
        return j
    if doc.sty[r] in "|>":
        # Lines of spaces wider than the content indent are content, though the scalar's own end
        # leaves them out; replacing the scalar takes them along.
        start = e if e > 0 and text[e - 1] in "\r\n" else next_line(text, e)
        out = _spaces_of_block_scalar(doc, r, start)
        return out if out > start else e
    return e


def node_extent(doc: Doc, r: int, above: int | None = None, replaced: bool = False) -> int:
    """The end of a node, with the blank lines of a keep scalar that ends it. A block collection
    also takes the comments of its last line and the comment lines indented deeper than
    ``above`` (the column of the entry that holds it; its own column when None). Behind a block
    scalar that does not keep its blank lines, those comments are taken only when the node is
    ``replaced``: left in place, one could be read as content of what takes its place."""
    last = _written(doc, r, r + doc.sz[r] - 1)
    ends_in_block = doc.kind[last] == K_SCALAR and doc.sty[last] in "|>"
    if ends_in_block:
        e = max(doc.en[r], scalar_extent(doc, last))
        # A keep scalar's lines end the node: a comment behind them stays where it is.
        if not replaced or last == r or scalar_header(doc, last)[0] == "+":
            return e
    else:
        e = doc.en[r]
    if doc.kind[r] in (K_MAP, K_SEQ) and doc.sty[r] == "b":
        # The comments of a block collection's last line, and the comment lines indented deeper
        # than its entries, belong to its last entry, so they belong to the collection.
        text = doc.text
        if not ends_in_block:
            e += len(_line_comment(text, e))  # in a block scalar, "#" is content
        kc = col(text, doc.st[r]) if above is None else above
        b = e if e > 0 and text[e - 1] in "\r\n" else next_line(text, e)
        owned = -1  # the end of the last comment line taken
        while b < len(text):
            m = _COMMENT_LINE(text, b)
            if m and len(m.group(1)) > kc:
                b = owned = next_line(text, m.end())
            elif ends_in_block and text[b : line_end(text, b)].strip(" \t") == "":
                b = next_line(text, b)  # blank lines behind a clipped scalar, before a comment
            else:
                break
        if owned >= 0:
            e = owned
    return e


def block_content_indent(doc: Doc, r: int) -> int | None:
    """The content indentation of the block scalar at row ``r``: what its indentation indicator
    says, else that of its first line that is not only spaces; None when it has neither."""
    text = doc.text
    indicator = scalar_header(doc, r)[1]
    if indicator is not None:
        # Counted from the column of the collection that holds the scalar, -1 at the top.
        p = r - 1
        while p >= 0 and not (doc.kind[p] in (K_MAP, K_SEQ) and p + doc.sz[p] > r):
            p -= 1
        return max((col(text, doc.st[p]) if p >= 0 else -1) + indicator, 0)
    j = next_line(text, doc.st[r])
    end = doc.en[r]
    while j < end:
        k = line_end(text, j)
        line = text[j:k]
        if line.strip(" ") != "":
            return len(line) - len(line.lstrip(" "))
        j = next_line(text, k)
    return None


# ---- the row table --------------------------------------------------------------------------


def splice(
    doc: Doc,
    a: int,
    b: int,
    new: str,
    lo: int,
    hi: int,
    rows: Doc | None,
    anc: list[int],
    ends: tuple[int, int] | None = None,
) -> None:
    """Replace text ``a:b`` by ``new`` and rows ``lo:hi`` by ``rows`` (offsets already final).

    ``anc`` are the collections that hold the change. ``ends`` is ``(old, new)``: the end of the
    changed node before and after, for ancestors that ended with it."""
    text = doc.text
    # A line that follows the change must still start a line. Every writer above sees to that;
    # this refuses the edit, rather than join two lines, should one of them ever not.
    # A flow collection has no lines to keep apart: an entry may go at the start of one.
    inside_flow = a == b and anc and doc.sty[anc[-1]] == "f"
    if b < len(text) and b and text[b - 1] in "\r\n" and not inside_flow:
        before = new[-1] if new else text[a - 1] if a else "\n"
        if before not in "\r\n\ufeff":
            raise refuse("other", "the edit would not read back")
    if doc.bounds is not None:
        doc.bounds.splice(text, a, b, new, rows, anc)
    delta = len(new) - (b - a)
    doc.text = text[:a] + new + text[b:]
    n_new = len(rows.kind) if rows is not None else 0
    n_row = len(doc.kind)
    if hi < n_row and delta:
        doc.ps[hi:] = [x + delta for x in doc.ps[hi:]]
        doc.st[hi:] = [x + delta for x in doc.st[hi:]]
        doc.en[hi:] = [x + delta for x in doc.en[hi:]]
    if rows is None:
        for lst in (doc.kind, doc.ps, doc.st, doc.en, doc.sz, doc.sty, doc.anc, doc.tag, doc.val):
            del lst[lo:hi]
    else:
        doc.kind[lo:hi] = rows.kind
        doc.ps[lo:hi] = rows.ps
        doc.st[lo:hi] = rows.st
        doc.en[lo:hi] = rows.en
        doc.sz[lo:hi] = rows.sz
        doc.sty[lo:hi] = rows.sty
        doc.anc[lo:hi] = rows.anc
        doc.tag[lo:hi] = rows.tag
        doc.val[lo:hi] = rows.val
    d_rows = n_new - (hi - lo)
    en = doc.en
    sty = doc.sty
    for r in reversed(anc):
        doc.sz[r] += d_rows
        e = en[r]
        if ends is not None and e == ends[0] and sty[r] != "f":
            en[r] = ends[1]
        elif e >= b:
            en[r] = e + delta
    doc.amap = None
    doc.exp = None
    doc.memo = None


def set_start(doc: Doc, anc: list[int], old: int, new: int) -> None:
    """The first child of a collection moved: the collections that began with it move too."""
    for r in reversed(anc):
        if doc.st[r] != old:
            break
        doc.st[r] = new
        if doc.ps[r] == old:
            doc.ps[r] = new


def scalar_rows(
    ps: int, st: int, en: int, style: str, anchor: str | None, tag: str | None, val: str
) -> Doc:
    d = Doc("")
    d.kind.append(K_SCALAR)
    d.ps.append(ps)
    d.st.append(st)
    d.en.append(en)
    d.sz.append(1)
    d.sty.append(style)
    d.anc.append(anchor)
    d.tag.append(tag)
    d.val.append(val)
    return d


def snippet_rows(snippet: str, pad: int, base: int, trail: int = 1, nl: str = "\n") -> Doc:
    """The rows of a collection written as ``snippet``. ``pad`` spaces are put before it for
    parsing (it continues a line that already holds ``- ``), and ``base`` is where its first
    character lands in the document."""
    # A final line break is added for parsing: the text after the snippet supplies it in the
    # document, and a keep scalar at the end holds its blank lines only because of it.
    text = " " * pad + snippet + nl * trail
    if not text.endswith(("\n", "\r")):
        text += nl  # a block scalar at the end is read with the break it is meant to have
    # The splice that puts these rows in holds them to the document's own depth limit.
    events = parse_events(text, sys.maxsize)
    docs, _ = T.build(text, events)
    d = docs[0]
    shift = base - pad
    if shift:
        d.ps[:] = [x + shift for x in d.ps]
        d.st[:] = [x + shift for x in d.st]
        d.en[:] = [x + shift for x in d.en]
    d.text = ""  # only the rows are wanted: the text is the caller's
    return d


def _strip_chomping(indicator: str, chomp: str) -> str:
    """What follows ``|`` or ``>`` in a header, with the chomping indicator made ``-``."""
    return indicator.replace(chomp, "-", 1) if chomp else "-" + indicator


def _unbroken(doc: Doc, r: int) -> bool:
    """Whether row ``r`` is a clipped or kept block scalar whose value ends without a break."""
    if doc.kind[r] != K_SCALAR or doc.sty[r] not in "|>":
        return False
    value = doc.val[r]
    return bool(value) and not value.endswith("\n") and scalar_header(doc, r)[0] != "-"


def open_end(doc: Doc) -> bool:
    """Whether the document ends in a block scalar that has no final line break only because
    the text ends there."""
    if not doc.kind or doc.text.endswith(("\n", "\r")):
        return False
    return _unbroken(doc, _written(doc, 0, len(doc.kind) - 1))


def keep_end(doc: Doc, was_open: bool, last: bool) -> None:
    """After an edit, keep a block scalar at the end of the input reading as its row says.

    ``was_open`` is ``open_end`` from before the edit; ``last`` says that no document follows.
    A scalar that now has a line break after it is given ``-``, and one that ends the text
    but should end in a break is given the break."""
    if was_open:
        for r in range(len(doc.kind)):
            if _unbroken(doc, r) and doc.en[r] < len(doc.text):
                _strip_header(doc, r)
    text = doc.text
    if not last or text.endswith(("\n", "\r")):
        return
    r = _written(doc, 0, len(doc.kind) - 1)
    if (
        r >= 0
        and doc.kind[r] == K_SCALAR
        and doc.sty[r] in "|>"
        and doc.en[r] == len(text)
        and doc.val[r].endswith("\n")
        and scalar_header(doc, r)[0] != "-"
        # A last line of spaces already reads as an ended one.
        and text[line_start(text, len(text)) :].strip(" ")
    ):
        end = len(text)
        rows = len(doc.kind)  # empty values after the scalar stay where it ends
        splice(doc, end, end, doc_break(doc, end), rows, rows, None, [])


def _strip_header(doc: Doc, r: int) -> None:
    st = doc.st[r]
    end = line_end(doc.text, st)
    new = _strip_chomping(doc.text[st + 1 : end], scalar_header(doc, r)[0])
    holders = [i for i in range(r) if i + doc.sz[i] > r]
    # The row is listed with the collections that hold it, so that its own end moves too.
    splice(doc, st + 1, end, new, r + 1, r + 1, None, [*holders, r])


def _largest(doc: Doc) -> int | None:
    """The most text a block scalar may be written with under the document's size limit."""
    return None if doc.bounds is None else doc.bounds.room(doc.text)


def new_block(
    doc: Doc,
    value: Any,
    indent: int,
    lay: W.Layout,
    inline_first: bool,
    pos: int,
    extra: int = 0,
    start: int | None = None,
) -> tuple[str, int]:
    """The block text for ``value`` that is followed by the document text from ``pos`` (and by
    ``extra`` line breaks of its own), and how many breaks follow it. ``start`` is where the
    text it replaces begins, when it replaces ``text[start:pos]``."""
    text = doc.text
    following = extra + following_breaks(text, pos)
    gone = "" if start is None else text[start:pos]
    after = comes_after(text, pos)
    block = W.block_text(value, indent, lay, inline_first, following, after, doc.bounds, gone)
    return block, following


def drop_first_row(d: Doc) -> Doc:
    for lst in (d.kind, d.ps, d.st, d.en, d.sz, d.sty, d.anc, d.tag, d.val):
        del lst[0]
    return d


# ---- layout of new text ---------------------------------------------------------------------


# How many of the entries nearest to a new string are looked at for its quoting. The number
# decides what is written, and keeps many additions to a long list from costing the square of its
# length.
SIBLINGS_LOOKED_AT = 16


def _hint_of(doc: Doc, row: int) -> str | None:
    """The quote of a quoted string, ":" for a plain one, None for a node that says nothing about
    quoting: a number, an empty value, a tagged node, a block scalar, an alias or a collection."""
    if doc.kind[row] != K_SCALAR or doc.tag[row] is not None:
        return None
    s = doc.sty[row]
    if s in "'\"":
        return s
    value = doc.val[row]
    if s == ":" and value and W.resolves_to_str(value):
        return ":"
    return None


def _quotes(doc: Doc, rows: list[int], flow: bool, key: bool) -> Any:
    """The quoting that the siblings ``rows``, nearest first, give a new string: ``(of the
    nearest, of the nearest whose quotes are a choice)``, or None when neither is quoted. The
    second is for a string that could be plain: quotes a sibling needs are not a style."""
    nearest = choice = None
    for row in rows:
        hint = _hint_of(doc, row)
        if hint is None:
            continue
        if hint == ":":
            break
        nearest = nearest or hint
        text = doc.val[row]
        if not W.misread(text) and W.plain_ok(text, flow, key):
            choice = hint
            break
    return None if nearest is None else (nearest, choice)


def sibling_hint(
    doc: Doc, parent: int, before_row: int | None = None, leaving: int = -1
) -> tuple[Any, Any]:
    """The quoting new strings take from the siblings in ``parent``, for its values and for its
    keys (see ``_quotes``). The entries nearest to the new one are looked at, those before
    ``before_row`` first and then those from it on; a key and its value are one entry. The entry
    whose key is at row ``leaving`` is being moved away, and is not a neighbour."""
    if parent < 0:
        return None, None
    sz = doc.sz
    end = parent + sz[parent]
    j = parent + 1
    is_map = doc.kind[parent] == K_MAP
    # An entry is the rows of its key and value; a list item is both.
    before: deque[tuple[int, int]] = deque(maxlen=SIBLINGS_LOOKED_AT)
    after: list[tuple[int, int]] = []
    while j < end:
        v = j + sz[j] if is_map else j
        if j == leaving:
            pass
        elif before_row is None or v < before_row:
            before.append((j, v))
        else:
            after.append((j, v))
            if len(after) >= SIBLINGS_LOOKED_AT:
                break
        j = v + sz[v]
    looked_at = [*reversed(before), *after][:SIBLINGS_LOOKED_AT]
    flow = doc.sty[parent] in "fp"
    return (
        _quotes(doc, [v for _, v in looked_at], flow, False),
        _quotes(doc, [k for k, _ in looked_at], flow, True) if is_map else None,
    )


def _step_of_map(doc: Doc, m: int, anc: list[int]) -> int | None:
    """The indentation step of block mapping ``m`` when it is the value of a key."""
    p = None
    for i, r in enumerate(anc):
        if r == m:
            p = anc[i - 1] if i else None
            break
    if p is None or doc.kind[p] != K_MAP or doc.sty[m] != "b":
        return None
    # the key of m is the row just before it when the key is a scalar
    key = m - 1
    if doc.kind[key] in (K_MAP, K_SEQ):
        return None
    t = doc.text
    d = col(t, doc.st[m]) - col(t, entry_start(doc, key))
    return d if d > 0 else None


def doc_step(doc: Doc, parent: int, anc: list[int]) -> int:
    """The document's block indentation step (the enclosing mapping's own step first,
    else the nearest preceding nested mapping's, else two)."""
    chain = [*anc]
    if parent >= 0 and (not chain or chain[-1] != parent):
        chain.append(parent)
    for m in reversed(chain):
        if doc.kind[m] == K_MAP:
            s = _step_of_map(doc, m, chain)
            if s:
                return s
    # the nearest nested block mapping before the parent
    limit = parent if parent >= 0 else len(doc.kind)
    kind = doc.kind
    sty = doc.sty
    text = doc.text
    for r in range(limit - 1, 0, -1):
        if kind[r] == K_MAP and sty[r] == "b" and kind[r - 1] == K_SCALAR:
            key = r - 1
            # the key must be a key: its text is followed by a colon
            c = colon_after(doc, key)
            if c < 0 or doc.st[r] <= c:
                continue
            d = col(text, doc.st[r]) - col(text, entry_start(doc, key))
            if d > 0 and only_blanks_before(text, entry_start(doc, key)):
                return d
    return 2


def make_layout(
    doc: Doc, parent: int, anc: list[int], before_row: int | None = None, leaving: int = -1
) -> W.Layout:
    """The layout for new block text inside collection ``parent``."""
    text = doc.text
    step = None
    seq_off = None
    if parent >= 0 and doc.kind[parent] == K_MAP and doc.sty[parent] == "b":
        for k, v in members(doc, parent):
            if doc.kind[v] == K_MAP and doc.sty[v] == "b" and step is None:
                step = col(text, doc.st[v]) - col(text, entry_start(doc, k))
            if doc.kind[v] == K_SEQ and doc.sty[v] == "b" and seq_off is None:
                seq_off = col(text, doc.st[v]) - col(text, entry_start(doc, k))
    elif parent > 0 and doc.kind[parent] == K_SEQ and doc.sty[parent] == "b":
        # A sequence nested in an item of this one lines up with it when this one is flush with
        # its key (a plain `key:` line, no properties).
        key = parent - 1
        if doc.kind[key] == K_SCALAR and only_blanks_before(text, doc.st[parent]):
            c = colon_after(doc, key)
            if 0 <= c < doc.st[parent] and text[c + 1 : doc.st[parent]].strip(" \t\r\n") == "":
                flush = col(text, doc.st[parent]) == col(text, entry_start(doc, key))
                seq_off = 0 if flush else None
    if step is None or step <= 0:
        step = doc_step(doc, parent, anc)
    if seq_off is None or seq_off < 0:
        seq_off = step
    hint, key_hint = sibling_hint(doc, parent, before_row, leaving)
    near = doc.en[parent] if parent >= 0 else 0
    return W.Layout(step, seq_off, doc_break(doc, near), hint, key_hint)


# ---- anchors in use -------------------------------------------------------------------------


def check_anchors_free(doc: Doc, lo: int, hi: int, self_row: int | None) -> None:
    """Refuse when an anchor defined inside rows ``lo:hi`` (other than ``self_row``'s) is used by
    an alias outside them."""
    anc = doc.anc
    inside = [r for r in range(lo, hi) if anc[r] is not None and r != self_row]
    if not inside:
        return
    am = T.alias_map(doc)
    if not am:
        return
    want = set(inside)
    for a, t in am.items():
        if t in want and not lo <= a < hi:
            raise refuse(
                "refused-alias", f"the anchor {anc[t]!r} is used by an alias outside the change"
            )


# ---- tags -----------------------------------------------------------------------------------


def tag_survives(tag: str | None, value: Any) -> bool:
    """Whether a tag still describes ``value`` (and reads back as exactly it)."""
    if tag is None:
        return False
    if tag == "!":
        return isinstance(value, str)
    core = _CORE_SCALAR_TAGS.get(tag)
    if core is None:
        # A local or foreign tag stays on a string; on any other value it would change what
        # the value reads back as.
        return not tag.startswith(_YAML) and isinstance(value, str)
    if core == "str":
        return isinstance(value, str)
    if core == "int":
        return isinstance(value, int) and not isinstance(value, bool)
    if core == "float":
        return isinstance(value, float)
    if core == "bool":
        return isinstance(value, bool)
    if core == "null":
        return value is None
    if core == "binary":
        return isinstance(value, (bytes, bytearray))
    if core == "map":
        return isinstance(value, dict) or (hasattr(value, "items") and not isinstance(value, str))
    return isinstance(value, (list, tuple))


def _is_null(doc: Doc, r: int) -> bool:
    if doc.kind[r] != K_SCALAR:
        return False
    tag = doc.tag[r]
    if tag is None:
        return doc.sty[r] == ":" and doc.val[r] in ("", "~", "null", "Null", "NULL")
    return tag == _YAML + "null" and doc.val[r] in ("", "~", "null", "Null", "NULL")


def props_text(doc: Doc, r: int, keep_tag: bool) -> str:
    """The properties of a node that survive an edit, as text ending in a space (or empty)."""
    ps, st = doc.ps[r], doc.st[r]
    if ps >= st:
        return ""
    toks = doc.text[ps:st].split()
    keep = [t for t in toks if t[0] == "&" or (t[0] == "!" and keep_tag)]
    return " ".join(keep) + " " if keep else ""


# ---- set a value ----------------------------------------------------------------------------

_MARKER = re.compile(r"(?m)^\ufeff?---(?=[ \t\r\n]|\Z)")


def root_marker_end(doc: Doc) -> int:
    """The position after the ``---`` that opens the document, or -1 without one."""
    end = -1
    for m in _MARKER.finditer(doc.text, 0, doc.ps[0]):
        end = m.end()
    return end


def _slot(doc: Doc, loc: Loc) -> tuple[str, int]:
    """How the node is reached: ``map`` / ``seq`` with the position after the ``:`` / ``-`` that
    leads to it (-1 for an explicit key without a ``:``), ``flow``, or ``root`` with the
    position after the document marker (-1 without one)."""
    p = loc.parent
    if p < 0:
        return "root", root_marker_end(doc)
    if doc.sty[p] in "fp":
        return "flow", -1
    if doc.kind[p] == K_MAP:
        c = colon_after(doc, loc.key, col(doc.text, doc.st[p]))
        return "map", (c + 1 if c >= 0 else -1)
    return "seq", dash_of(doc, p, loc.index, loc.prev_end) + 1


def _slot_col(doc: Doc, loc: Loc, slot_kind: str, ind_end: int) -> int | None:
    """The column of the key or dash that leads to the node (None at the root)."""
    if loc.tight:
        return None
    if slot_kind == "map":
        return col(doc.text, entry_start(doc, loc.key))
    if slot_kind == "seq":
        return col(doc.text, ind_end - 1)
    return None


def _line_comment(text: str, pos: int) -> str:
    # A comment right after a line break is a line of its own, not a trailing comment.
    if pos > 0 and text[pos - 1] in "\r\n":
        return ""
    m = _COMMENT(text, pos)
    return (m.group(1) + m.group(2)) if m else ""


def _header_comment(doc: Doc, r: int) -> str:
    """The comment on the header line of the block scalar at row ``r``, with the white space
    before it; "" for any other node. It is not part of the value, so it outlives it."""
    if doc.kind[r] != K_SCALAR or doc.sty[r] not in "|>":
        return ""
    m = _HEADER(doc.text, doc.st[r])
    return _line_comment(doc.text, m.end() if m else doc.st[r] + 1)


def replace_value(doc: Doc, loc: Loc, value: Any, keep_tag: bool = False) -> None:
    """Make the node at ``loc`` hold ``value``, changing only that node's text. ``keep_tag``:
    the node is the same collection, emptied, and stays tagged as it was."""
    r = loc.row
    if loc.alias:
        raise refuse("refused-alias", "the path goes through an alias")
    parent = loc.parent
    pflow = parent >= 0 and doc.sty[parent] in "fp"
    check_anchors_free(doc, r, r + doc.sz[r], r)
    tv = value
    new_tag: str | None = None
    source = value if type(value) is W.Source else None
    if source is not None:  # copied or moved: checked as its value, written as it was
        tv = source.value
        new_tag = source.tag
    elif isinstance(value, Tagged):
        new_tag = value.tag
        tv = value.value
    is_bytes = isinstance(tv, (bytes, bytearray, memoryview))
    if is_bytes and source is None:
        new_tag = _YAML + "binary"
    old_tag = doc.tag[r]
    keep_old = keep_tag or (new_tag is None and tag_survives(old_tag, tv))
    # A custom tag stays on a scalar; one that described a collection says nothing of a scalar.
    if keep_old and not keep_tag and doc.kind[r] in (K_MAP, K_SEQ) and not W.is_collection(tv):
        keep_old = old_tag == "!" or old_tag.startswith(_YAML)
    row_tag = old_tag if keep_old else new_tag
    anchor = doc.anc[r]
    if tv is None and new_tag is None and _is_null(doc, r) and not (source and source.token):
        return  # an existing null keeps its spelling
    if new_tag is not None:
        spelled = source.spelled if source else W.tag_text(new_tag)
        pr = ("&" + anchor + " " if anchor else "") + spelled + " "
    else:
        pr = props_text(doc, r, keep_old)
    slot_kind, ind_end = _slot(doc, loc)
    coll = W.is_collection(tv)
    if coll and len(tv) > 0:
        _put_collection(doc, loc, tv, pr, anchor, row_tag, slot_kind, ind_end, pflow)
    else:
        # A tag the caller gives says what the text is; one that stays changes nothing.
        given = new_tag is not None
        if source is not None:
            tv, is_bytes = source, False
        _put_inline(
            doc, loc, tv, coll, is_bytes, pr, anchor, row_tag, given, slot_kind, ind_end, pflow
        )


def _inline_target(
    doc: Doc, loc: Loc, slot_kind: str, ind_end: int, emptied: bool = False
) -> tuple[int, int, str, str]:
    """Where inline text for the node goes: ``(a, b, prefix, suffix)``; the node's text from
    ``a`` to ``b`` is replaced by ``prefix + new + suffix``."""
    r = loc.row
    text = doc.text
    k = doc.kind[r]
    st0, en0 = doc.st[r], doc.en[r]
    ps0 = doc.ps[r] if k != K_ALIAS else st0
    if k == K_SCALAR and ps0 == st0 == en0:  # nothing there yet
        if slot_kind in ("map", "seq"):
            a = ind_end
            if text[a : a + 1] in (" ", "\t"):
                a += 1
                prefix = ""
            else:
                prefix = " "
        elif slot_kind == "root":
            a = ind_end if ind_end >= 0 else st0
            prefix = " " if ind_end >= 0 and text[a : a + 1] not in (" ", "\t") else ""
            if prefix == "" and ind_end >= 0 and text[a : a + 1] in (" ", "\t"):
                a += 1
        else:
            a = st0
            prefix = ""
            if loc.parent >= 0 and doc.kind[loc.parent] == K_MAP and loc.key >= 0:
                # A flow mapping key with no value: `b` or `b:` right before a comma. The value
                # needs its colon (`b:2` would be one plain scalar), and a space after it.
                if a == doc.en[loc.key]:
                    # Right behind a "?", an alias, an anchor or a tag, ":" would be read
                    # as part of it ("?:" is a plain scalar).
                    key = loc.key
                    empty_key = doc.st[key] == doc.en[key] and doc.kind[key] == K_SCALAR
                    prefix = " : " if empty_key or doc.kind[key] == K_ALIAS else ": "
                elif text[a - 1 : a] == ":":
                    if text[a : a + 1] in (" ", "\t"):
                        a += 1
                    else:
                        prefix = " "
        suffix = " " if text[a : a + 1] == "#" else ""
        return a, a, prefix, suffix
    if k in (K_MAP, K_SEQ) and doc.sty[r] == "b" and slot_kind in ("map", "seq"):
        # a block collection becomes inline: it stays on the key's line, with the comment there
        # An emptied collection is what a removal leaves: comments stay as they were.
        e2 = node_extent(doc, r, _slot_col(doc, loc, slot_kind, ind_end), not emptied)
        return (
            ind_end,
            e2 + (len(_line_comment(text, e2)) if e2 == en0 else 0),
            " ",
            (_line_comment(text, ind_end) if ps0 > ind_end else ""),
        )
    if k == K_SCALAR and doc.sty[r] in "|>":
        b = scalar_extent(doc, r)
    else:
        replaced = slot_kind != "root" and not emptied
        b = node_extent(doc, r, replaced=replaced) if k in (K_MAP, K_SEQ) else en0
    return ps0, b, "", ""


def _put_inline(
    doc, loc, tv, is_empty_coll, is_bytes, pr, anchor, row_tag, given, slot_kind, ind_end, pflow
):
    r = loc.row
    text = doc.text
    k = doc.kind[r]
    en0 = doc.en[r]
    sty0 = doc.sty[r] if k == K_SCALAR else ":"
    old_block = k == K_SCALAR and sty0 in "|>"
    en_ext = scalar_extent(doc, r) if old_block else en0
    empty_old = k == K_SCALAR and doc.ps[r] == doc.st[r] == en0
    nl = doc_break(doc, en0)
    row_kind = K_SCALAR
    blk = None
    wants_block = type(tv) is StyledStr and tv.hint in "|>" and not pflow
    wants_block = wants_block and (slot_kind != "map" or ind_end >= 0)
    if wants_block and _put_block(doc, loc, tv, pr, anchor, row_tag, slot_kind, ind_end):
        return
    block = tv.block if type(tv) is W.Source and not pflow else None
    fits = block is not None and (slot_kind != "map" or ind_end >= 0)
    if fits and _put_block(doc, loc, block, pr, anchor, row_tag, slot_kind, ind_end):
        return
    if is_empty_coll:
        content = "[]" if isinstance(tv, (list, tuple)) else "{}"
        style = "f"
        valtext = None
        row_kind = K_SEQ if content == "[]" else K_MAP
    elif is_bytes:
        import base64

        content = base64.b64encode(bytes(tv)).decode("ascii")
        style = ":"
        valtext = content
    elif type(tv) is W.Source:
        content, style, valtext = tv.written(pflow, False)
        if not content:
            pr = pr.rstrip()  # an empty value: nothing stands behind its tag
    else:
        if type(tv) is StyledStr:
            pass  # the wrapper says how; a block style that did not fit is double-quoted
        elif isinstance(tv, str) and old_block and not pflow:
            blk = _block_for(doc, loc, r, tv, sty0, en0, en_ext, nl)
        elif isinstance(tv, str) and "\n" in tv and k in (K_MAP, K_SEQ) and doc.sty[r] == "b":
            # Text with line breaks that takes the place of a block collection is new content,
            # so it is a literal block; over a scalar or a flow collection it stays on its line.
            blk = _block_over_collection(doc, loc, tv, slot_kind, ind_end, nl)
        if blk is not None:
            content, style, valtext = blk, sty0 if old_block else "|", tv
        else:
            hint = sty0 if sty0 in "'\"" and not empty_old else None
            # Only an untagged plain string lets the text that replaces it stay plain.
            kept = (
                k == K_SCALAR
                and sty0 == ":"
                and not empty_old
                and doc.tag[r] is None
                and W.plain_misread(doc.val[r])
            )
            content, style, valtext = W.scalar_inline(tv, hint, pflow, False, given, kept)
    if slot_kind == "map" and ind_end < 0:
        _set_missing_colon(doc, loc, pr, content, style, anchor, row_tag, valtext, row_kind)
        return
    a, b, prefix, suffix = _inline_target(doc, loc, slot_kind, ind_end, is_empty_coll)
    comment = _header_comment(doc, r)
    if blk is not None and comment:
        header, brk, rest = content.partition(nl)
        full = prefix + pr + header + comment + brk + rest + suffix
    else:
        full = prefix + pr + content + comment + suffix
    if b > a and text[b - 1] in "\r\n" and not full.endswith(("\r", "\n")):
        full += nl  # the old text ended with its line break (a keep scalar): give it back
    ps_new = a + len(prefix)
    st_new = ps_new + len(pr)
    en_new = st_new + len(content.rstrip("\r\n"))
    if blk is not None:
        en_new += len(comment)  # it is inside the block scalar's text
    if row_kind == K_SCALAR:
        rows = scalar_rows(ps_new, st_new, en_new, style, anchor, row_tag, valtext)
    else:
        rows = scalar_rows(ps_new, st_new, st_new + 2, "f", anchor, row_tag, "")
        rows.kind[0] = row_kind
        rows.val[0] = None
    splice(doc, a, b, full, r, r + doc.sz[r], rows, loc.anc, (en0, rows.en[0]))


def _put_block(doc, loc, tv, pr, anchor, row_tag, slot_kind, ind_end) -> bool:
    """Write ``tv``, a string hinted as a block scalar or one taken along with its lines, where
    the node is; False when no block style can hold it there."""
    r = loc.row
    text = doc.text
    k = doc.kind[r]
    en0 = doc.en[r]
    nl = doc_break(doc, en0)
    old_block = k == K_SCALAR and doc.sty[r] in "|>"
    if slot_kind == "root":
        par = -1
        ci = make_layout(doc, -1, [], None).step
    else:
        lay = make_layout(doc, loc.parent, loc.anc, r)
        if slot_kind == "map":
            par = col(text, entry_start(doc, loc.key))
            ci = par + lay.step
        else:
            par = col(text, ind_end - 1)
            ci = par + 2
    chomp = None
    if old_block:
        chomp = scalar_header(doc, r)[0]
        ci = block_content_indent(doc, r) or ci
    a, b, prefix, suffix = _inline_target(doc, loc, slot_kind, ind_end)
    # A comment on the line goes behind the header: after the content it would be part of it.
    if old_block:
        tail = _header_comment(doc, r)
    elif suffix.strip():
        tail = suffix
    else:
        tail = _line_comment(text, b)
        b += len(tail)
    if tail and tail[0] not in " \t":
        tail = " " + tail
    moved = type(tv) is W.MovedBlock
    if moved:
        ci = tv.indent(ci, par)
    after = comes_after(text, b)
    if after is not None and after >= ci:
        return False  # the comment below would be read as content
    for style in (tv.style,) if moved else W.block_styles(tv.hint):
        if moved:
            res = tv.written(ci, par, nl, _largest(doc))
        else:
            res = W.block_scalar(tv, style, ci, nl, chomp, par, False, _largest(doc))
        if res is None:
            continue
        body, t = res
        unbuilt = type(body) is W.Unbuilt
        header, brk, rest = body.partition(nl)
        body = header + tail + brk + rest
        if tv.keeps() if moved else header.endswith("+"):
            extra = t - following_breaks(text, b)
            if extra < 0:
                continue  # blank lines that follow would become part of the value
            body += nl * extra
        broken = b > a and text[b - 1] in "\r\n"
        # A moved scalar may end with a line break at a place where the text does not.
        broken = broken or (moved and t > 0 and b >= len(text))
        if broken and not body.endswith(("\r", "\n")):
            body += nl  # the old text ended with its line break: give it back
        ps_new = a + len(prefix)
        st_new = ps_new + len(pr)
        rows = scalar_rows(
            ps_new,
            st_new,
            st_new + len(body.rstrip("\r\n")),
            style,
            anchor,
            row_tag,
            str.__add__(tv, ""),
        )
        if unbuilt:
            raise doc.bounds.too_large()
        splice(doc, a, b, prefix + pr + body, r, r + doc.sz[r], rows, loc.anc, (en0, rows.en[0]))
        return True
    return False


def _block_over_collection(doc, loc, tv, slot_kind, ind_end, nl) -> str | None:
    """A literal block scalar for ``tv`` where a collection stood (None: it cannot be one)."""
    text = doc.text
    if slot_kind in ("map", "seq") and _line_comment(text, ind_end).strip():
        return None  # a comment on the key's line would end up in the scalar
    if slot_kind == "map":
        lay = make_layout(doc, loc.parent, loc.anc, loc.row)
        par = col(text, entry_start(doc, loc.key))
        ci = par + lay.step
    elif slot_kind == "seq":
        lay = make_layout(doc, loc.parent, loc.anc, loc.row)
        par = col(text, ind_end - 1)
        ci = par + 2
    elif slot_kind == "root":
        par = 0
        ci = make_layout(doc, -1, [], None).step
    else:
        return None
    res = W.block_scalar(tv, "|", ci, nl, None, par, False, _largest(doc))
    if res is None or res[1] > 1 or swallows_from(text, doc.en[loc.row]) >= ci:
        return None
    end = node_extent(doc, loc.row, _slot_col(doc, loc, slot_kind, ind_end), True)
    after = comes_after(text, end)
    if after is not None and after >= ci:  # a comment that stays would be read as content
        return None
    if slot_kind == "root" and res[0][1:2].isdigit():
        return None  # an indentation indicator at the root reads differently; quote instead
    if type(res[0]) is W.Unbuilt:
        raise doc.bounds.too_large()
    return res[0]


def _block_for(doc, loc, r, tv, sty0, en0, en_ext, nl) -> str | None:
    """A literal or folded scalar holding ``tv`` laid out like the old one (None: it cannot)."""
    text = doc.text
    chomp, ind = scalar_header(doc, r)
    p = loc.parent
    par = col(text, doc.st[p]) if p >= 0 else 0
    # A root node is read as if its parent were at column -1: `|1` there means no indentation.
    ipar = par if p >= 0 else -1
    ci = block_content_indent(doc, r)
    if ind is not None:
        ci = ipar + ind
    elif ci is None:
        ci = par + 2
    res = W.block_scalar(tv, sty0, ci, nl, chomp, ipar, ind is not None, _largest(doc))
    if res is None or swallows_from(text, en_ext) >= ci:
        return None  # blank lines that follow would become part of the value
    body, t = res
    unbuilt = type(body) is W.Unbuilt
    new_incl = body.split(nl, 1)[0].endswith("+")
    old_incl = en_ext > en0 and text[en_ext - 1] in "\r\n"
    if new_incl:
        extra = t - following_breaks(text, en_ext)
        if extra < 0:
            return None  # blank lines that follow would become part of the value
        body += nl * extra
    elif old_incl:
        body += nl
    if unbuilt:
        raise doc.bounds.too_large()
    return body


def _set_missing_colon(doc, loc, pr, content, style, anchor, row_tag, valtext, kind):
    """The value of an explicit key that has no ``:`` line goes on a line of its own."""
    text = doc.text
    key = loc.key
    c = col(text, entry_start(doc, key))
    nl = doc_break(doc, doc.en[key])
    a = line_end(text, doc.en[key])
    lead = nl + " " * c + ": "
    full = lead + pr + content
    ps_new = a + len(lead)
    st_new = ps_new + len(pr)
    rows = scalar_rows(ps_new, st_new, st_new + len(content), style, anchor, row_tag, valtext)
    if kind != K_SCALAR:  # an empty collection
        rows.kind[0], rows.val[0] = kind, None
    r = loc.row
    splice(doc, a, a, full, r, r + doc.sz[r], rows, loc.anc, (doc.en[r], rows.en[0]))


def _put_collection(doc, loc, tv, pr, anchor, row_tag, slot_kind, ind_end, pflow):  # noqa: C901
    """A non-empty collection becomes the node: in flow style where the node is in a flow
    collection or was one, else in block style under the key or after the dash."""
    r = loc.row
    text = doc.text
    k = doc.kind[r]
    anc = loc.anc
    if slot_kind == "map" and ind_end < 0 and not pflow:
        # An explicit key with no ":" line: it gets one, and the collection follows it.
        a = line_end(text, doc.en[loc.key])
        lead = doc_break(doc, doc.en[loc.key]) + " " * col(text, entry_start(doc, loc.key)) + ":"
        ind_end = a + len(lead)
        empty = scalar_rows(ind_end, ind_end, ind_end, ":", None, None, "")
        splice(doc, a, a, lead, r, r + 1, empty, anc, (doc.en[r], ind_end))
        text = doc.text
    old_flow = k in (K_MAP, K_SEQ) and doc.sty[r] in "fp"
    inner = tv.value if isinstance(tv, Tagged) else tv
    hinted = getattr(inner, "hint", None)  # a Flow or Block wrapper
    if pflow or (hinted == "f" if hinted else old_flow):
        a, b, prefix, suffix = _inline_target(doc, loc, slot_kind, ind_end)
        flow = W.flow_text(tv, None, doc.bounds, text[a:b])
        full = prefix + pr + flow + _header_comment(doc, r) + suffix
        base = a + len(prefix) + len(pr)
        if doc.bounds is not None:
            doc.bounds.fits(flow, text[a:b])
        rows = snippet_rows(flow, 0, base)
        rows.ps[0] = a + len(prefix)
        rows.anc[0] = anchor
        rows.tag[0] = row_tag
        if b > a and text[b - 1] in "\r\n":
            full += doc_break(doc, b)  # as above: the old text ended with its line break
        splice(doc, a, b, full, r, r + doc.sz[r], rows, anc, (doc.en[r], rows.en[0]))
        return
    is_seq = isinstance(inner, (list, tuple))
    p = loc.parent
    st0 = doc.st[r]
    ps0 = doc.ps[r] if k != K_ALIAS else st0
    empty_old = k == K_SCALAR and ps0 == st0 == doc.en[r]
    if slot_kind == "root":
        lay = make_layout(doc, -1, [], None)
        lay.hint = lay.key_hint = None
        indent = col(text, st0) if (k in (K_MAP, K_SEQ) and only_blanks_before(text, st0)) else 0
    else:
        lay = make_layout(doc, p, anc, r)
        lay.hint = lay.key_hint = None  # a new collection's strings are not its siblings' kind
        if slot_kind == "map":
            kc = col(text, entry_start(doc, loc.key))
            indent = kc + (lay.seq_off if is_seq else lay.step)
        else:
            indent = col(text, ind_end - 1) + 2
    nl = lay.nl
    comment = _header_comment(doc, r)
    # what the key's line keeps: the comment that is on it
    later_line = ind_end >= 0 and ps0 > ind_end and bool(_BRK.search(text, ind_end, ps0))
    if slot_kind == "root":
        marker = ind_end
        on_marker_line = marker >= 0 and not _BRK.search(text, marker, ps0)
        if marker >= 0 and (empty_old or on_marker_line):
            a = marker
            if empty_old:
                tail = _line_comment(text, marker)
                b = a + len(tail)
            else:
                tail = ""
                b = scalar_extent(doc, r) if k == K_SCALAR else doc.en[r]
                tail = _line_comment(text, b)
                b += len(tail)
                tail = comment or tail
            head = (" " + pr.rstrip() if pr else "") + tail
            consumed = b > a and text[b - 1] in "\r\n"
            block, fol = new_block(doc, tv, indent, lay, False, b, 1 if consumed else 0, a)
            full = head + nl + block
            if consumed:
                full += nl
            base = a + len(head) + len(nl)
            rows = snippet_rows(block, 0, base, fol, nl)
            props_at = a + 1  # after the space that follows the marker
        else:
            a = ps0
            if indent and not pr and only_blanks_before(text, a):
                a = line_start(text, a)  # the new text brings its own indentation
            elif not pr and only_blanks_before(text, a):
                ls = line_start(text, a)
                if "\t" in text[ls:a]:
                    # A tab cannot indent a block collection, so it goes with the old value;
                    # a byte order mark stays.
                    a = ls + text[ls:a].count("\ufeff")
            props_at = a  # the properties lead the new text
            b = node_extent(doc, r)
            if b == doc.en[r]:
                b += len(_line_comment(text, b))
            consumed = b > a and text[b - 1] in "\r\n"
            block, fol = new_block(doc, tv, indent, lay, False, b, 1 if consumed else 0, a)
            above = comment.lstrip() + nl if comment else ""
            full = above + pr.rstrip() + nl + block if pr else above + block
            base = a + len(full) - len(block)
            props_at += len(above)
            if consumed:
                full += nl
            rows = snippet_rows(block, 0, base, fol, nl)
        rows.ps[0] = props_at if pr else rows.st[0]
        rows.anc[0] = anchor
        rows.tag[0] = row_tag
        splice(doc, a, b, full, r, r + doc.sz[r], rows, anc, (doc.en[r], rows.en[0]))
        return
    a = ind_end
    if empty_old:
        tail = _line_comment(text, ind_end)
        b = a + len(tail)
    elif later_line:
        tail = _line_comment(text, ind_end)
        b = node_extent(doc, r, _slot_col(doc, loc, slot_kind, ind_end), True)
        if b == doc.en[r]:
            b += len(_line_comment(text, b))
        if comment:  # the key's line is taken: the header's comment goes on the next
            tail += nl + " " * indent + comment.lstrip()
    else:
        if k in (K_MAP, K_SEQ) and doc.sty[r] == "b":
            # A block collection that starts on the key's line takes its comments along.
            b0 = node_extent(doc, r, _slot_col(doc, loc, slot_kind, ind_end), True)
            tail = ""
        else:
            b0 = scalar_extent(doc, r) if k == K_SCALAR else doc.en[r]
            tail = _line_comment(text, b0)
        b = b0 + len(tail)
        tail = comment or tail
    compact = slot_kind == "seq" and not pr and not tail.strip()
    consumed = b > a and text[b - 1] in "\r\n"
    if compact:
        block, fb = new_block(doc, tv, indent, lay, True, b, 1 if consumed else 0, a)
        rows = snippet_rows(block, indent, a + 1, fb, nl)
        full = " " + block
        rows.ps[0] = rows.st[0]
    else:
        block, fb = new_block(doc, tv, indent, lay, False, b, 1 if consumed else 0, a)
        head = (" " + pr.rstrip() if pr else "") + tail
        # A value placed deep renders to far more text than it holds: keep few copies of it,
        # so it is read back before the new text is put together, and then let go.
        rows = snippet_rows(block, 0, a + len(head) + len(nl), fb, nl)
        full = head + nl + block
        del block
        rows.ps[0] = a + 1 if pr else rows.st[0]
    rows.anc[0] = anchor
    rows.tag[0] = row_tag
    if b > a and text[b - 1] in "\r\n":
        full += nl  # the old text ended with its line break (a keep scalar): give it back
    splice(doc, a, b, full, r, r + doc.sz[r], rows, anc, (doc.en[r], rows.en[0]))


# ---- insert ---------------------------------------------------------------------------------


def _spaces_of_block_scalar(doc: Doc, last: int, b: int) -> int:
    """Where the lines of spaces that end the block scalar at row ``last`` stop, from ``b``.

    The scalar's own end leaves out white-space-only lines, but one with more spaces than the
    content indent is content (`x`, then a line of three spaces under an indent of two, reads
    as `x` and a line holding one space). Text added after the scalar has to follow it."""
    ci = block_content_indent(doc, last)
    if ci is None:
        return b
    text = doc.text
    n = len(text)
    out = b
    j = b
    while j < n:
        k = line_end(text, j)
        line = text[j:k]
        if line.strip(" ") != "":
            break
        if len(line) > ci:
            out = next_line(text, k)
        j = next_line(text, k)
    return out


def entry_end(doc: Doc, key: int, val: int, key_col: int, after_scalar: bool = False) -> int:
    """The position after the last line of an entry (or item) of a block collection: its value,
    the rest of that line, its break, and comment lines that are indented deeper than the key."""
    text = doc.text
    e = max(node_extent(doc, val), doc.en[key])
    tail = _written(doc, key, val + doc.sz[val] - 1)
    if tail < val and doc.kind[tail] == K_SCALAR and doc.sty[tail] in "|>":
        e = max(e, scalar_extent(doc, tail))  # the key ends the entry
    b = e if e > 0 and e > doc.en[val] and text[e - 1] in "\r\n" else next_line(text, e)
    if after_scalar and doc.kind[tail] == K_SCALAR and doc.sty[tail] in "|>" and e == doc.en[tail]:
        b = _spaces_of_block_scalar(doc, tail, b)
    # deeper comment lines
    while b < len(text):
        m = re.compile(r"([ \t]*)#[^\r\n]*").match(text, b)
        if m and len(m.group(1)) > key_col:
            b = next_line(text, m.end())
        else:
            break
    return b


def insert_member(
    doc: Doc, loc: Loc, key: str, value: Any, by_text: bool = True, leaving: int = -1
) -> None:
    """Add ``key: value`` at the end of the mapping at ``loc``. A key that reads as ``key`` is
    replaced, matched by its text as a pointer does; with ``by_text`` off the caller has
    already looked for the exact key and found none (a key with a local tag is another key)."""
    p = loc.row
    if loc.alias:
        raise refuse("refused-alias", "the path goes through an alias")
    v, kr = T.find_member(doc, p, key) if by_text and isinstance(key, str) else (-1, -1)
    if v == -2:
        raise refuse("refused-ambiguous", f"more than one key reads {key!r}")
    if v >= 0:
        child = Loc()
        child.row = v
        child.key = kr
        child.parent = p
        child.anc = [*loc.anc, p]
        replace_value(doc, child, value)
        return
    anc = [*loc.anc, p]
    text = doc.text
    if doc.sty[p] == "p":
        _braces_for_pair(doc, p, loc.anc)
    if doc.sty[p] == "f":
        _insert_flow(doc, p, anc, None, key, value, leaving)
        return
    ents = members(doc, p)
    lk, lv = ents[-1]
    kcol = col(text, entry_start(doc, lk))
    lay = make_layout(doc, p, anc, None, leaving)
    pos = entry_end(doc, lk, lv, kcol, True)
    at_end_no_break = pos >= len(text) and (not text or text[-1] not in "\r\n")
    snippet, fol = new_block(doc, {key: value}, kcol, lay, False, pos, 0 if at_end_no_break else 1)
    if at_end_no_break:
        new = lay.nl + snippet
        base = pos + len(lay.nl)
    else:
        new = snippet + lay.nl
        base = pos
    rows = drop_first_row(snippet_rows(snippet, 0, base, fol, lay.nl))
    old_end = doc.en[p]
    hi = p + doc.sz[p]
    splice(doc, pos, pos, new, hi, hi, rows, anc, (old_end, rows.en[1]))


def insert_entry(doc: Doc, loc: Loc, index: int, key: Any, value: Any) -> None:
    """Add ``key: value`` before entry ``index`` of the mapping at ``loc`` (past the end:
    after the last). The caller has checked that the mapping has no such key."""
    p = loc.row
    if loc.alias:
        raise refuse("refused-alias", "the path goes through an alias")
    ents = members(doc, p)
    if index >= len(ents):
        insert_member(doc, loc, key, value, False)
        return
    anc = [*loc.anc, p]
    text = doc.text
    if doc.sty[p] == "p":
        _braces_for_pair(doc, p, loc.anc)
    if doc.sty[p] == "f":
        _insert_flow(doc, p, anc, index, key, value)
        return
    lk, lv = ents[index]
    start = entry_start(doc, lk)
    kcol = col(text, start)
    lay = make_layout(doc, p, anc, lv)
    own_line = only_blanks_before(text, start)
    if own_line:
        pos = leading_comments_start(doc, line_start(text, start), kcol, index > 0)
        pos += text.startswith("\ufeff", pos)  # a byte order mark stays in front
        snippet, fol = new_block(doc, {key: value}, kcol, lay, False, pos, 1)
        new = snippet + lay.nl
        rows = drop_first_row(snippet_rows(snippet, 0, pos, fol, lay.nl))
    else:
        # the entry shares its line with an outer "- ": the new one takes that line
        pos = start
        snippet, fol = new_block(doc, {key: value}, kcol, lay, True, pos, 1)
        new = snippet + lay.nl + " " * kcol
        rows = drop_first_row(snippet_rows(snippet, kcol, pos, fol, lay.nl))
    old_st = doc.st[p]
    splice(doc, pos, pos, new, lk, lk, rows, anc)
    if index == 0 and own_line:
        set_start(doc, anc, old_st, pos + kcol)


def _bare_mark(doc: Doc, kid: int, is_map: bool) -> bool:
    """Whether a flow member or item ends in its ``?``: an empty key with an empty value. The
    ``?`` needs white space after it, so no ``,``, ``}`` or ``]`` may be written against it."""
    if not is_map:
        if doc.sty[kid] != "p":
            return False
        kid += 1
    end = doc.en[kid + doc.sz[kid]]
    return doc.st[kid] == doc.en[kid] == end and doc.text[end - 1] == "?"


def _insert_flow(
    doc: Doc, p: int, anc: list[int], index: int | None, key: Any, value: Any, leaving: int = -1
) -> None:
    """Add a member or item to a flow collection at ``index`` (None: the end)."""
    is_map = doc.kind[p] == K_MAP
    before_row = None
    if index is not None:  # the siblings nearest to that position
        for i, entry in enumerate(members(doc, p) if is_map else items(doc, p)):
            if i == index:
                before_row = entry[0] if is_map else entry
                break
    hint, key_hint = sibling_hint(doc, p, before_row, leaving)
    if W.is_collection(value):
        hint = None  # a new collection's strings are not its siblings' kind
    if is_map:
        ktxt = W.scalar_inline(key, key_hint, True, True)[0]
        item = ktxt + ": " + W.flow_text(value, hint, doc.bounds)
    else:
        item = W.flow_text(value, hint, doc.bounds)
    if doc.bounds is not None:
        doc.bounds.fits(item, "")
    n = doc.sz[p]
    if is_map:
        ents = members(doc, p)
        kids = [(entry_start(doc, k), max(doc.en[v], doc.en[k]), k) for k, v in ents]
    else:
        kids = [(doc.ps[c], doc.en[c], c) for c in items(doc, p)]
    if not kids:
        a = doc.st[p] + 1
        new = item
        row_at = p + 1
    elif index is None or index >= len(kids):
        a = kids[-1][1]
        new = (" , " if _bare_mark(doc, kids[-1][2], is_map) else ", ") + item
        row_at = p + n
    else:
        a = kids[index][0]
        new = item + ", "
        row_at = kids[index][2]
    snippet = item
    off = a + new.index(item)
    if is_map:
        txt = "{" + snippet + "}"
        d = snippet_rows(txt, 0, off - 1)
    else:
        txt = "[" + snippet + "]"
        d = snippet_rows(txt, 0, off - 1)
    rows = drop_first_row(d)
    splice(doc, a, a, new, row_at, row_at, rows, anc)


def insert_item(doc: Doc, loc: Loc, index: int | None, value: Any) -> None:
    """Add ``value`` as item ``index`` (None: the end) of the sequence at ``loc``."""
    p = loc.row
    if loc.alias:
        raise refuse("refused-alias", "the path goes through an alias")
    anc = [*loc.anc, p]
    text = doc.text
    kids = items(doc, p)
    n = len(kids)
    if index is None:
        index = n
    if index < 0 or index > n:
        raise refuse("patch-path", f"index {index} is out of range")
    if doc.sty[p] == "f":
        _insert_flow(doc, p, anc, index, None, value)
        return
    lay = make_layout(doc, p, anc, kids[index] if index < n else None)
    dcol = col(text, doc.st[p])
    if index == n:
        last = kids[-1]
        pos = entry_end(doc, last, last, dcol, True)
        at_end_no_break = pos >= len(text) and (not text or text[-1] not in "\r\n")
        snippet, fol = new_block(doc, [value], dcol, lay, False, pos, 0 if at_end_no_break else 1)
        if at_end_no_break:
            new = lay.nl + snippet
            base = pos + len(lay.nl)
        else:
            new = snippet + lay.nl
            base = pos
        rows = drop_first_row(snippet_rows(snippet, 0, base, fol, lay.nl))
        old_end = doc.en[p]
        hi = p + doc.sz[p]
        splice(doc, pos, pos, new, hi, hi, rows, anc, (old_end, rows.en[0]))
        return
    c = kids[index]
    _, pe = item_at(doc, p, index)
    dash = dash_of(doc, p, index, pe)
    only_blanks_before_text = only_blanks_before(text, dash)
    if only_blanks_before_text:
        pos = leading_comments_start(doc, line_start(text, dash), dcol, index > 0)
        snippet, fol = new_block(doc, [value], dcol, lay, False, pos, 1)
        new = snippet + lay.nl
        rows = drop_first_row(snippet_rows(snippet, 0, pos, fol, lay.nl))
    else:
        # the item shares its line with an outer "- ": the new item takes that line
        pos = dash
        pad = " " * col(text, dash)
        snippet, fol = new_block(doc, [value], dcol, lay, True, pos, 1)
        new = snippet + lay.nl + pad
        rows = drop_first_row(snippet_rows(snippet, dcol, pos, fol, lay.nl))
    old_st = doc.st[p]
    splice(doc, pos, pos, new, c, c, rows, anc)
    if index == 0 and only_blanks_before_text:
        set_start(doc, anc, old_st, pos + dcol)


def leading_comments_start(doc: Doc, ls: int, key_col: int, has_prev: bool) -> int:
    """Move up over the comment lines directly above the line at ``ls`` that lead its entry."""
    text = doc.text
    a = ls
    while a > 0:
        pls = prev_line(text, a)
        line = text[pls:a]
        stripped = line.strip(" \t\r\n\ufeff")
        if not stripped.startswith("#"):
            break
        indent = len(line) - len(line.lstrip(" \t"))
        if has_prev and indent > key_col:
            break
        a = pls
    return a


# ---- remove ---------------------------------------------------------------------------------


def remove_node(doc: Doc, loc: Loc) -> None:
    """Remove the member the path leads to."""
    if loc.alias:
        raise refuse("refused-alias", "the path goes through an alias")
    p = loc.parent
    if p < 0:
        raise refuse("patch-invalid", "the document root cannot be removed")
    text = doc.text
    r = loc.row
    anc = loc.anc
    is_map = doc.kind[p] == K_MAP
    if is_map:
        k = loc.key
        lo = k
        hi = r + doc.sz[r]
    else:
        lo = r
        hi = r + doc.sz[r]
    check_anchors_free(doc, lo, hi, None)
    n = T.count_items(doc, p)
    if n == 1 and doc.sty[p] == "f" and "#" in _flow_cut(doc, loc, lo, is_map)[2]:
        _remove_flow(doc, loc, lo, hi, is_map)  # a comment stays, and the brackets with it
        return
    if n == 1:
        # the collection would be empty: it becomes {} or []
        pl = Loc()
        pl.tight = True
        pl.row = p
        pl.anc = anc[:-1]
        pl.parent = anc[-2] if len(anc) >= 2 else -1
        if pl.parent >= 0:
            if doc.kind[pl.parent] == K_MAP:
                ents = members(doc, pl.parent)
                pl.key = next(eol for eol, val2 in ents if val2 == p)
            else:
                pl.index = [c for c in items(doc, pl.parent)].index(p)
                _, pl.prev_end = item_at(doc, pl.parent, pl.index)
        empty: Any = {} if is_map else []
        if doc.sty[p] == "p":
            # an implicit pair becomes an empty mapping
            _replace_pair(doc, pl, p)
            return
        kcol = None
        if doc.sty[p] == "b":
            kcol = col(text, entry_start(doc, lo)) if is_map else col(text, doc.st[p])
            s0 = entry_start(doc, lo) if is_map else doc.st[p]
            lead = leading_comments_start(doc, line_start(text, s0), kcol, False)
            lead_end = line_start(text, s0) if only_blanks_before(text, s0) else lead
        replace_value(doc, pl, empty, keep_tag=doc.tag[p] is not None)
        if kcol is not None:
            _drop_entry_comments(doc, p, anc[:-1], kcol, lead, lead_end)
        return
    if doc.sty[p] in "fp":
        _remove_flow(doc, loc, lo, hi, is_map)
        return
    # block collection
    kcol = col(text, entry_start(doc, lo)) if is_map else col(text, doc.st[p])
    if is_map:
        s = entry_start(doc, lo)
    else:
        _, pe = item_at(doc, p, loc.index)
        s = dash_of(doc, p, loc.index, pe)
    has_prev = lo > p + 1 if is_map else loc.index > 0
    if not only_blanks_before(text, s):
        # first entry of a compact collection after "- " or "? ": remove up to the next entry
        nxt = _next_start(doc, p, lo, hi, is_map)
        old_st = doc.st[p]
        first = lo == p + 1
        splice(doc, s, nxt, "", lo, hi, None, anc)
        if first:
            set_start(doc, anc, old_st, s)
        return
    ls = line_start(text, s)
    a = leading_comments_start(doc, ls, kcol, has_prev)
    b = entry_end(doc, lo if is_map else r, r, kcol, True)
    # a white-space-only line after a block scalar would join it once the entry is gone
    is_last = hi == p + doc.sz[p]
    keep_prev = False
    if is_last and lo > p + 1 or (is_last and not is_map and r > p + 1):
        prev_last = _prev_value_row(doc, p, lo)
        if prev_last >= 0 and doc.kind[prev_last] == K_SCALAR and doc.sty[prev_last] in "|>":
            # blank lines after a keep scalar belong to its value; they must not grow
            keep_prev = scalar_header(doc, prev_last)[0] == "+"
            while b < len(text):
                eol = line_end(text, b)
                seg = text[b:eol]
                if seg.strip(" \t") == "" and (seg or keep_prev):
                    b = next_line(text, eol)
                else:
                    break
    if b >= len(text) and (not text or text[-1] not in "\r\n") and a > 0 and not keep_prev:
        # the last line has no break of its own: the break before it goes with it
        pls = prev_line(text, a)
        a = pls + len(text[pls:a].rstrip("\r\n"))
    ends = None
    if is_last:
        ends = (doc.en[r], _prev_end_before(doc, p, lo))
    first = lo == p + 1
    new_st = None
    if first:
        nstart = entry_start(doc, hi) if is_map else dash_of(doc, p, 1, doc.en[r])
        new_st = a + (nstart - b)
    old_st = doc.st[p]
    splice(doc, a, b, "", lo, hi, None, anc, ends)
    if new_st is not None:
        set_start(doc, anc, old_st, new_st)
    _keep_blanks_out(doc, lo, a, anc)


def _keep_blanks_out(doc: Doc, lo: int, pos: int, anc: list[int]) -> None:
    """After a removal at ``pos`` (before row ``lo``): when a block scalar now comes right
    before it, the blank lines that follow must not join its value."""
    r = _written(doc, 0, lo - 1)
    if r < 0 or doc.kind[r] != K_SCALAR or doc.sty[r] not in "|>":
        return
    text = doc.text
    if pos != line_start(text, pos) or text[doc.en[r] : pos].strip(" \t\r\n"):
        return
    keep = scalar_header(doc, r)[0] == "+"
    ci = block_content_indent(doc, r)
    cuts = []
    j = pos
    while j < len(text):
        k = line_end(text, j)
        if text[j:k].strip(" \t") != "":
            break
        # A keep scalar counts every blank line. Under the others a line wider than the
        # indent is content if it stays, so the whole line goes.
        if keep or (ci is not None and k - j > ci):
            cuts.append((j, next_line(text, k)))
        j = next_line(text, k)
    for a, b in reversed(cuts):
        splice(doc, a, b, "", lo, lo, None, anc)


_COMMENT_LINE = re.compile(r"([ \t]*)#[^\r\n]*").match


def _drop_entry_comments(
    doc: Doc, p: int, anc: list[int], key_col: int, lead: int, lead_end: int
) -> None:
    """A collection emptied by a removal is now ``{}`` or ``[]`` at row ``p``. The comment lines the
    removed entry owned go with it: those right above it when the collection is the document's
    root (``lead:lead_end``), and those below it indented deeper than its key."""
    text = doc.text
    q = doc.en[p]
    if text[q : line_end(text, q)].strip(" \t") == "":
        j = nxt = next_line(text, q)
        while j < len(text):
            m = _COMMENT_LINE(text, j)
            if m is None or len(m.group(1)) <= key_col:
                break
            j = next_line(text, m.end())
        if j > nxt:
            # With no final line break in the input, the break before the comment goes too.
            a = nxt
            if j >= len(text) and text[-1] not in "\r\n":
                a = q
            splice(doc, a, j, "", p + 1, p + 1, None, anc)
    if lead < lead_end and not anc:
        splice(doc, lead, lead_end, "", 0, 0, None, [])


def _prev_value_row(doc: Doc, p: int, lo: int) -> int:
    """The last row of the child before row ``lo`` in collection ``p``."""
    return lo - 1 if lo - 1 > p else -1


def _prev_end_before(doc: Doc, p: int, lo: int) -> int:
    """The end of the child of collection ``p`` that comes just before row ``lo``."""
    j = p + 1
    last = -1
    end = p + doc.sz[p]
    while j < lo and j < end:
        last = j
        j += doc.sz[j]
    return doc.en[last] if last >= 0 else doc.en[p]


def _next_start(doc: Doc, p: int, lo: int, hi: int, is_map: bool) -> int:
    """Where the entry after rows ``lo:hi`` begins."""
    if is_map:
        return entry_start(doc, hi)
    return dash_of(doc, p, 1, doc.en[lo])


# The commas between flow entries, and the comments, in which a comma is only text.
_SEPARATORS = re.compile(r"#[^\r\n]*|,").finditer
# What follows a flow entry on its line: its comma and its comment.
_ENTRY_TAIL = re.compile(r"[ \t]*(,)?[ \t]*(?:#[^\r\n]*)?").match


def _without_comma(text: str, a: int, b: int) -> str | None:
    """``text[a:b]``, what is between two flow entries, without its comma; None without one."""
    for m in _SEPARATORS(text, a, b):
        if m[0] == ",":
            return text[a : m.start()] + text[m.end() : b]
    return None


def _flow_cut(doc: Doc, loc: Loc, lo: int, is_map: bool) -> tuple[int, int, str]:
    """``(a, b, new)``: how the text of a flow collection changes when the entry at row ``lo``
    goes. A comment goes with the entry when it stands directly above it, at the end of its
    line, or below it and indented deeper; every other comment stays."""
    text = doc.text
    p = loc.parent
    if is_map:
        ents = members(doc, p)
        spans = [(entry_start(doc, k), max(doc.en[v], doc.en[k])) for k, v in ents]
        idx = next(i for i, (k, _) in enumerate(ents) if k == lo)
    else:
        kids = items(doc, p)
        spans = [(doc.ps[c], doc.en[c]) for c in kids]
        idx = kids.index(loc.row)
    s, e = spans[idx]
    first, last = idx == 0, idx == len(spans) - 1
    prev_e = doc.st[p] + 1 if first else spans[idx - 1][1]
    stop = doc.en[p] - 1 if last else spans[idx + 1][0]
    if "#" not in text[prev_e:s] and "#" not in text[e:stop]:
        if not last:
            return s, stop, ""
        prev = (members(doc, p)[idx - 1][0] if is_map else items(doc, p)[idx - 1]) if idx else 0
        spaced = text[e : e + 1] in (" ", "\t", "\r", "\n")
        return prev_e, e, " " if idx and not spaced and _bare_mark(doc, prev, is_map) else ""
    ls = line_start(text, s)
    # A comma that leads the entry's line goes with it.
    led = ls >= prev_e and text[ls:s].strip(" \t") == ","
    own = led or (ls >= prev_e and only_blanks_before(text, s))
    line = text[ls : line_end(text, s)]
    column = col(text, s) if own else len(line) - len(line.lstrip(" \t"))
    lead = leading_comments_start(doc, ls, column, not first) if own else s
    tail = _ENTRY_TAIL(text, e)
    end = tail.end()
    whole = text[end : end + 1] in ("\r", "\n")
    if whole:
        j = next_line(text, end)
        while j < stop:
            k = line_end(text, j)
            body = text[j:k].lstrip(" \t")
            if not body.startswith("#") or k - j - len(body) <= column:
                break
            end, j = k, next_line(text, k)
        if own:
            end = next_line(text, end)
    before, after = text[prev_e:lead], text[end:stop]
    if not last and lead == s and "#" not in after:
        return s, stop, ""  # every comment here is the entry's own
    if not led and tail[1] is None:  # its comma is further on, or the one before it goes
        rest = _without_comma(text, end, stop)
        if rest is not None:
            after = rest
        elif not first:
            cut = _without_comma(text, prev_e, lead)
            before = before if cut is None else cut
    if not whole:
        new = before + (text[ls:s] if own else "") + after
        if last and not after and "#" not in before.rstrip().rpartition("\n")[2]:
            new = before.rstrip()  # the closing bracket joins the entry that is now last
    else:
        new = (before if own else before.rstrip(" \t")) + after
    if not first and new[:1] not in (" ", "\t", "\r", "\n"):
        prev = members(doc, p)[idx - 1][0] if is_map else items(doc, p)[idx - 1]
        if _bare_mark(doc, prev, is_map):
            new = " " + new
    return prev_e, stop, new


def _remove_flow(doc: Doc, loc: Loc, lo: int, hi: int, is_map: bool) -> None:
    a, b, new = _flow_cut(doc, loc, lo, is_map)
    splice(doc, a, b, new, lo, hi, None, loc.anc)


def _braces_for_pair(doc: Doc, p: int, anc: list[int]) -> None:
    """An implicit pair inside a flow sequence (``[a: 0]``) gets the braces of the mapping it
    stands for (``[{a: 0}]``), so that it can take more members."""
    size = doc.sz[p]
    s, e = doc.st[p], doc.en[p]
    rows = Doc("")
    for name in ("kind", "ps", "st", "en", "sz", "sty", "anc", "tag", "val"):
        setattr(rows, name, list(getattr(doc, name)[p : p + size]))
    for name in ("ps", "st", "en"):
        col_ = getattr(rows, name)
        col_[1:] = [x + 1 for x in col_[1:]]
    # A "?" with nothing after it needs white space before the "}".
    close = " }" if doc.text[s:e] == "?" else "}"
    end = e + 1 + len(close)
    rows.ps[0], rows.st[0], rows.en[0], rows.sty[0] = s, s, end, "f"
    splice(doc, s, e, "{" + doc.text[s:e] + close, p, p + size, rows, anc, (e, end))


def _replace_pair(doc: Doc, pl: Loc, p: int) -> None:
    """An implicit pair inside a flow sequence, emptied: it becomes ``{}``."""
    anc = pl.anc
    rows = Doc("")
    s = doc.st[p]
    rows.kind.append(K_MAP)
    rows.ps.append(s)
    rows.st.append(s)
    rows.en.append(s + 2)
    rows.sz.append(1)
    rows.sty.append("f")
    rows.anc.append(None)
    rows.tag.append(None)
    rows.val.append(None)
    splice(doc, s, doc.en[p], "{}", p, p + doc.sz[p], rows, anc)
