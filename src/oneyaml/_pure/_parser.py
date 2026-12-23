"""A YAML 1.2.2 scanner and parser in one pass, producing events as tuples.

The parser reads the decoded text with compiled regular expressions and ``str`` methods, keeps
block structure on explicit stacks (so nesting depth never becomes recursion) and appends one
tuple per event to a list. Offsets are indices into the decoded text.

Event tuples (the first item is the kind):

``(STREAM_START,)``
``(STREAM_END, end)``
``(DOC_START, start, end, explicit, version, tags)``
    ``start:end`` is the ``---`` marker (empty when the document starts without one);
    ``version`` is ``(major, minor)`` or ``None``; ``tags`` maps the handles the document's
    ``%TAG`` directives declare to their prefixes (``None`` when there are none).
``(DOC_END, start, end, explicit)``
``(SEQ_START, props, start, anchor, tag, flow)`` and ``(MAP_START, ...)`` the same
    ``props`` is where the node's anchor or tag begins (``start`` when it has none); ``start``
    is the first character of the collection (the ``[`` or ``{``, the first ``-``, ``?`` or
    key); ``tag`` is resolved (``tag:yaml.org,2002:str``, ``!local``, ``!`` for the bare
    non-specific tag); the text as written is ``text[props:start]``.
``(SEQ_END, end)`` and ``(MAP_END, end)``
    ``end`` is the end of the last item.
``(SCALAR, props, start, end, anchor, tag, style, value)``
    ``style`` is one of ``:`` (plain), ``'``, ``"``, ``|`` and ``>``; ``start:end`` is the
    scalar as written, quotes and block header included; ``value`` is the decoded text. An
    empty node has ``start == end`` and style ``:``.
``(ALIAS, start, end, name)``

Everything between the spans (white space, comments, indicators) is trivia a lossless layer
can re-read with the same regular expressions.
"""

from __future__ import annotations

import re
import sys
from bisect import bisect_left, bisect_right
from collections.abc import Callable, Iterator
from contextlib import suppress
from itertools import islice

from .._errors import YAMLError, make_error

(
    STREAM_START,
    STREAM_END,
    DOC_START,
    DOC_END,
    SEQ_START,
    SEQ_END,
    MAP_START,
    MAP_END,
    SCALAR,
    ALIAS,
) = range(10)

DEFAULT_MAX_DEPTH = 10_000

_Always = Callable[[str, int], re.Match[str]]


def _always(pattern: str) -> _Always:
    """``match`` of a pattern that matches at every position (it can match nothing)."""
    return re.compile(pattern).match  # type: ignore[return-value]


_CMT = r"(?<![^ \t\r\n\ufeff])#[^\r\n]*"  # a byte order mark may precede a comment at a line start
# White space, comments and line breaks. Group 1 is the indentation of the last line reached
# (it takes part only when a line break was crossed).
_SKIP = _always(rf"[ \t]*(?:{_CMT})?(?:(?:\r\n|\r|\n)( *)[ \t]*(?:{_CMT})?)*")
_INLINE = _always(r"[ \t]*")
_RUN_B = _always(r"[^\r\n:#]*")
_RUN_F = _always(r"[^\r\n:#,\[\]{}]*")
# From the end of a scalar line to the next content: blank lines, then the indentation.
_CONT = _always(r"[ \t]*(?:\r\n|\r|\n)(?:[ \t]*(?:\r\n|\r|\n))*( *)[ \t]*")
_ANCHOR = re.compile(r"[^ \t\r\n,\[\]{}]+").match
_TAG = re.compile(r"!(?:([0-9A-Za-z-]*)!)?([0-9A-Za-z\-#;/?:@&=+$_.~*'()%]*)").match
_URI_CHAR = _always(r"[0-9A-Za-z\-#;/?:@&=+$,_.!~*'()\[\]%]*")
# The closing quote is not followed by another: ``'a''b`` is not closed.
_SQ = re.compile(r"'[^']*(?:''[^']*)*'(?!')").match
_DQ = re.compile(r'"[^"\\]*(?:\\.[^"\\]*)*"', re.S).match
# Folding starts at the beginning of a run of blanks, so a long run is scanned once.
_FOLD = re.compile(r"(?<![ \t])[ \t]*(?:\r\n|\r|\n)(?:[ \t]*(?:\r\n|\r|\n))*[ \t]*")
_HEADER = re.compile(r"[|>](?:([1-9])([+-])?|([+-])([1-9])?)?").match
_LEAD = _always(r"(?:[ ]*(?:\r\n|\r|\n))*( *)")
_DIRECTIVE = re.compile(r"%([^ \t\r\n]+)([^\r\n]*)").match
# Only spaces and tabs separate a directive's parameters: U+0085, U+00A0 and the like are part of
# the word they stand in, unlike for str.split.
_PARAMS = re.compile(r"[^ \t]+").findall
# A %TAG prefix (productions 93 to 95): URI characters, the first not a flow indicator.
# A run of characters is one step for the matcher, so that a long prefix costs no memory: only a
# percent escape starts another.
_URI_RUN = r"[0-9A-Za-z\-#;/?:@&=+$,_.!~*'()\[\]]*"
_TAG_PREFIX = re.compile(rf"(?![,\[\]]){_URI_RUN}(?:%[0-9A-Fa-f]{{2}}{_URI_RUN})*").fullmatch
_NONPRINTABLE = re.compile(
    "[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x84\x86-\x9f\ud800-\udfff\ufffe\uffff]"
)
_BAD_PERCENT = re.compile(r"%(?![0-9A-Fa-f]{2})")
_HEX = "0123456789abcdefABCDEF"

_ESCAPES = {
    "0": "\0", "a": "\a", "b": "\b", "t": "\t", "\t": "\t", "n": "\n", "v": "\v", "f": "\f",
    "r": "\r", "e": "\x1b", " ": " ", '"': '"', "/": "/", "\\": "\\", "N": "\x85", "_": "\xa0",
    "L": "\u2028", "P": "\u2029",
}  # fmt: skip
_HEX_LEN = {"x": 2, "u": 4, "U": 8}
_DQ_TOKEN = re.compile(
    # An escaped break takes the empty lines after it along: each of them is a line feed.
    r"\\(?:(?P<brk>(?:\r\n|\r|\n)[ \t]*(?:(?:\r\n|\r|\n)[ \t]*)*)"
    r"|u(?P<hi>[Dd][89ABab][0-9A-Fa-f]{2})\\u(?P<lo>[Dd][C-Fc-f][0-9A-Fa-f]{2})"
    r"|(?P<c>.))"
    # A run of blanks is taken whole, so a long run is scanned once.
    r"|(?P<fold>[ \t]*(?:\r\n|\r|\n)(?:[ \t]*(?:\r\n|\r|\n))*[ \t]*)|(?P<blank>[ \t]+)",
    re.S,
)
_BODY_CACHE: dict[int, re.Pattern[str]] = {}

# Characters that cannot begin a plain scalar.
_INDICATORS = frozenset(",[]{}#&*!|>'\"%@`")
_WS = " \t\r\n"


def linecol(s: str, off: int) -> tuple[int, int]:
    """The 1-based line and column of an offset (LF, CRLF and lone CR are one break each). A byte
    order mark that starts a line of a document prefix takes no column."""
    head = s[:off]
    if "\r" in head:
        parts = re.split(r"\r\n|\r|\n", head)
        line, col = len(parts), len(parts[-1]) + 1
    else:
        line = head.count("\n") + 1
        col = len(head) - (head.rfind("\n") + 1) + 1
    if "\ufeff" in head:
        col -= _prefix_marks(s, off - col + 1, off)
    return line, col


def _prefix_marks(s: str, ls: int, off: int) -> int:
    """How many byte order marks at the start of the line that begins at ``ls`` come before
    ``off`` and begin a document prefix (so they are no column)."""
    if not s.startswith("\ufeff", ls):
        return 0
    end = ls + 1
    while s.startswith("\ufeff", end):
        end += 1
    if ls:
        starts = [m.end() for m in _BREAK.finditer(s, 0, ls)]
        if not (_in_prefix(s, ls, -1, starts) or _BOM_LINE(s, end)):
            return 0
    return min(end, off) - ls


def _fail(s: str, off: int, message: str, category: str = "syntax", marks: int = 0) -> YAMLError:
    """``marks`` byte order marks before ``off`` on its line take no column."""
    line, col = linecol(s, off)
    col -= marks
    err = make_error(message, category, line, col, off)
    err.offset = off  # type: ignore[attr-defined]
    return err


def _last_line_start(s: str, a: int, b: int, ls: int) -> int:
    k = max(s.rfind("\n", a, b), s.rfind("\r", a, b))
    return k + 1 if k >= 0 else ls


def _fold_repl(m: re.Match[str]) -> str:
    t = m.group()
    k = t.count("\n") + t.count("\r") - t.count("\r\n")
    return " " if k == 1 else "\n" * (k - 1)


def _unescape(s: str, raw: str, base: int) -> str:
    """The value of the inside of a double-quoted scalar (escapes and line folding)."""
    out: list[str] = []
    pos = 0
    n = len(raw)
    search = _DQ_TOKEN.search
    while True:
        m = search(raw, pos)
        if m is None:
            out.append(raw[pos:])
            return "".join(out)
        out.append(raw[pos : m.start()])
        g = m.lastgroup
        pos = m.end()
        if g == "fold":
            f = m.group("fold")
            k = f.count("\n") + f.count("\r") - f.count("\r\n")
            out.append(" " if k == 1 else "\n" * (k - 1))
        elif g == "brk":
            f = m.group("brk")
            out.append("\n" * (f.count("\n") + f.count("\r") - f.count("\r\n") - 1))
        elif g == "blank":
            out.append(m.group())
        elif g == "lo":
            hi, lo = int(m.group("hi"), 16), int(m.group("lo"), 16)
            out.append(chr(0x10000 + ((hi - 0xD800) << 10) + (lo - 0xDC00)))
        else:
            ch = m.group("c")
            simple = _ESCAPES.get(ch)
            if simple is not None:
                out.append(simple)
                continue
            cnt = _HEX_LEN.get(ch)
            if cnt is None:
                raise _fail(s, base + m.start() + 1, f"unknown escape sequence \\{ch}")
            for k in range(cnt):
                if pos + k >= n or raw[pos + k] not in _HEX:
                    raise _fail(s, base + pos + k, "an escape needs hexadecimal digits")
            code = int(raw[pos : pos + cnt], 16)
            if code > 0x10FFFF or 0xD800 <= code <= 0xDFFF:
                raise _fail(s, base + m.start(), "escape is not a character (lone surrogate)")
            out.append(chr(code))
            pos += cnt


def _block_value(text: str, ci: int, style: str, chomp: str, final_break: bool) -> str:
    """Value of a block scalar body (``text`` is the body lines, breaks normalised to LF)."""
    lines = text.split("\n")
    if final_break:
        lines.pop()
    if ci:
        pre = " " * ci
        lines = [ln[ci:] if ln.startswith(pre) else "" for ln in lines]
    last = len(lines) - 1
    while last >= 0 and not lines[last]:
        last -= 1
    trailing = len(lines) - 1 - last
    if last < 0:
        return "\n" * trailing if chomp == "+" else ""
    content = lines[: last + 1]
    if style == "|":
        body = "\n".join(content)
    else:
        lead = 0
        while not content[lead]:
            lead += 1
        parts = ["\n" * lead, content[lead]]
        prev = content[lead]
        blanks = 0
        for ln in content[lead + 1 :]:
            if not ln:
                blanks += 1
                continue
            if prev[0] in " \t" or ln[0] in " \t":
                parts.append("\n" * (blanks + 1))
            else:
                parts.append(" " if not blanks else "\n" * blanks)
            parts.append(ln)
            prev = ln
            blanks = 0
        body = "".join(parts)
    if chomp == "-":
        return body
    if chomp == "+":
        return body + "\n" * (trailing + (1 if final_break else 0))
    return body + "\n" if (trailing or final_break) else body


def _body_re(ci: int) -> re.Pattern[str]:
    pat = _BODY_CACHE.get(ci)
    if pat is None:
        # At indent 0 (a top-level scalar) a document marker ends the body.
        guard = r"(?!\ufeff|(?:---|\.\.\.)(?:[ \t\r\n]|\Z))" if ci == 0 else ""
        sp = f" {{{ci}}}" if ci else ""
        pat = re.compile(rf"(?:(?:{sp}{guard}[^\r\n]*| *)(?:\r\n|\r|\n))*(?:{sp}{guard}[^\r\n]+)?")
        if len(_BODY_CACHE) > 256:
            _BODY_CACHE.clear()
        _BODY_CACHE[ci] = pat
    return pat


def _block_scalar(s: str, j: int, n: int, pi: int) -> tuple[int, str]:
    """Scan a literal or folded scalar whose indicator is at ``j``; parent indent is ``pi``.

    Returns the end of the scalar (just before its last line break) and its value."""
    style = s[j]
    m = _HEADER(s, j)
    assert m is not None
    if m.group(1):
        indent, chomp = int(m.group(1)), m.group(2) or ""
    else:
        indent, chomp = (int(m.group(4)) if m.group(4) else 0), m.group(3) or ""
    h = m.end()
    if h < n and s[h] == "0":
        raise _fail(s, h, "a block scalar indentation indicator cannot be zero")
    k = _INLINE(s, h).end()
    if k < n and s[k] == "#":
        if k == h:
            raise _fail(s, k, "a comment needs a space before it")
        k = _line_end(s, k)
    if k < n and s[k] not in "\r\n":
        raise _fail(s, k, "unexpected text after a block scalar header")
    hdr_end = k
    if k >= n:
        return hdr_end, ""
    n0 = n
    if not s.endswith(("\n", "\r")):
        # The break is added so that the last line can be matched like any other.
        s += "\n"
        n += 1
    b = k + 2 if s.startswith("\r\n", k) else k + 1
    lead = _LEAD(s, b)
    first = len(lead.group(1))
    lead_end = lead.start(1)
    seg = s[b:lead_end]
    longest = max((len(x) for x in re.split(r"\r\n|\r|\n", seg)), default=0) if seg else 0
    if indent:
        ci = pi + indent
    elif lead.end() >= n or s[lead.end()] == "\ufeff" or (not first and _marker_at(s, lead.end())):
        # No content line: the text ends, or a mark or a document marker starts a line.
        ci = max(pi + 1, longest + 1)
    elif first <= pi:
        if s[lead_end + first] == "\t":
            # A comment may follow a tab, so what is wrong is the first character after it.
            # A line with nothing else is judged by what follows the scalar.
            at = _INLINE(s, lead_end + first).end()
            if at < n and s[at] not in "#\r\n":
                raise _fail(s, at, "a tab cannot indent a block scalar")
        # No content line: blank lines of any width are empty lines, not content.
        ci = max(pi + 1, longest + 1)
    else:
        if longest > first:
            raise _fail(s, lead_end + first, "a leading blank line has too many spaces")
        ci = first
    body = _body_re(ci).match(s, b)
    assert body is not None
    e = body.end()
    if e < n and s[e] in " \t":
        _check_tab_line(s, e)
    if e == b:
        return hdr_end, ""
    region = s[b:e]
    if "\r" in region:
        region = region.replace("\r\n", "\n").replace("\r", "\n")
    final_break = True
    if e > n0 and s[max(s.rfind("\n", k, n0), s.rfind("\r", k, n0)) + 1 : n0].strip(" "):
        # The input ends on a line of text, so the value has no final line break (production
        # 165). A last line of spaces is read as though it were ended.
        final_break = False
        region = region[:-1]
    value = _block_value(region, ci, style, chomp, final_break)
    e -= 2 if s.startswith("\r\n", e - 2) else 1
    return min(e, n0), value


def _tab_gap(s: str, a: int, b: int, fmin: int) -> bool:
    """Whether a blank line of ``s[a:b]`` has a tab before ``fmin`` spaces. It is then no empty
    line of a scalar (productions 70 and 64), so a plain scalar cannot continue past it."""
    return (
        s.find("\t", a, b) >= 0
        and re.search(rf"[\r\n](?! {{{fmin}}}) *\t[ \t]*[\r\n]", s[a:b]) is not None
    )


def _check_tab_line(s: str, p: int) -> None:
    """Only spaces come before the first comment line after a block scalar (productions 64 and
    169). A line of white space with a tab is a comment line of the stream (78), so from ``p``,
    where the scalar ended, nothing but such lines and comments may be left in the document."""
    m = _TAB_LINE(s, p)
    if m is None:
        return
    q = _PREFIX_LINES(s, p).end()
    if q < len(s) and not (s[q - 1] in "\r\n\ufeff" and _marker_at(s, q)):
        raise _fail(s, m.end(1), "a tab cannot follow a block scalar before more content")


def _line_end(s: str, k: int) -> int:
    """The index of the next line break at or after ``k`` (or the end of the text)."""
    a = s.find("\n", k)
    if a < 0:
        a = len(s)
    # Look for a bare carriage return only up to the line feed: a search of the whole rest of the
    # text would make a run of short lines quadratic.
    b = s.find("\r", k, a)
    return a if b < 0 else b


_BOM_LINE = re.compile(r"(?:---|\.\.\.)(?=[ \t\r\n]|$)|[ \t]*(?:#[^\r\n]*)?(?=[\r\n]|$)").match
_BREAK = re.compile(r"\r\n|\r|\n")
# Blank and comment lines, marks included, up to whatever comes after them.
_PREFIX_LINES = re.compile(
    r"(?:\ufeff*[ \t]*(?:#[^\r\n]*)?(?:\r\n|\r|\n))*\ufeff*[ \t]*(?:#[^\r\n]*)?"
).match
_TAB_LINE = re.compile(r"( *)\t[ \t]*(?=[\r\n]|$)").match
_PREFIX_LINE = re.compile(r"\ufeff*[ \t]*(?:#[^\r\n]*)?$").match
_END_LINE = re.compile(r"\.\.\.(?:[ \t]+#[^\r\n]*|[ \t]*)$").match
_PROPS_SEQ = re.compile(
    r"[&!][^ \t\r\n]*(?:[ \t]+[&!][^ \t\r\n]*)*[ \t]*(?:#[^\r\n]*)?"
    r"(?:\r\n|\r|\n)[ \t]*-(?:[ \t\r\n]|$)"
).match


def explicit_key_marks(s: str) -> dict[int, int]:
    """For each ``?``: the index of the event read after it, and the offset just past it, which
    is where an empty key is. Only an error report asks, so the text is read again."""
    marks: dict[int, int] = {}
    with suppress(YAMLError):  # the key in question was read before whatever fails
        _parse(s, [(STREAM_START,)], sys.maxsize, False, marks=marks)
    return marks


def empty_key_offset(s: str, events: list[tuple], i: int) -> int:
    """Where the empty key that is event ``i`` is, for an error report: after its properties or
    its ``?``, or at its ``:``."""
    e = events[i]
    off = e[2]
    if e[4] is None and e[5] is None:
        return explicit_key_marks(s).get(i, off)
    while off and s[off - 1] in " \t":
        off -= 1
    return off


def _merge(s: str, oa, ot, anchor, tag, pos: int):
    """Properties given on two lines, joined; a property given twice is an error."""
    if oa is not None:
        if anchor is not None:
            raise _fail(s, pos, "a node has one anchor")
        anchor = oa
    if ot is not None:
        if tag is not None:
            raise _fail(s, pos, "a node has one tag")
        tag = ot
    return anchor, tag


def _marker_at(s: str, j: int) -> bool:
    return s.startswith(("---", "..."), j) and (j + 3 >= len(s) or s[j + 3] in _WS)


def _quoted(s: str, j: int, n: int, fmin: int) -> tuple[int, str, bool]:
    """Scan a quoted scalar at ``j``; returns its end, value and whether it spans lines.
    An error it raises carries ``quote_at``, where the scalar it gave up on began."""
    q = s[j]
    m = (_SQ if q == "'" else _DQ)(s, j)
    try:
        if m is None:
            fault = _line_fault(s, j, n, fmin) or (n, "quoted scalar is not closed")
        else:
            e = m.end()
            raw = s[j + 1 : e - 1]
            multi = "\n" in raw or "\r" in raw
            fault = _line_fault(s, j, e, fmin) if multi else None
        if fault is None:
            if q == "'":
                if "'" in raw:
                    raw = raw.replace("''", "'")
                if multi:
                    raw = _FOLD.sub(_fold_repl, raw)
            elif multi or "\\" in raw:
                raw = _unescape(s, raw, j + 1)
            return e, raw, multi
        at, message = fault
        if q == '"':
            _unescape(s, s[j + 1 : at], j + 1)  # a bad escape before the fault comes first
        raise _fail(s, at, message)
    except YAMLError as exc:
        exc.quote_at = j  # type: ignore[attr-defined]
        raise


def _line_fault(s: str, j: int, end: int, fmin: int) -> tuple[int, str] | None:
    """The first line of the quoted scalar at ``j``, read up to ``end``, that cannot continue
    it: where and why. The closing quote is part of its line: ``---"`` is no marker, and a quote
    at the margin is a line with content."""
    body = s[j + 1 : end]
    fault = None
    marker = re.search(r"(?:\r\n|\r|\n)(---|\.\.\.)(?=[ \t\r\n]|\Z)", body)
    if marker:
        # `...x` would be text, so what follows the marker is what cannot belong.
        fault = j + 1 + marker.end(1), "document marker inside a quoted scalar"
    if fmin > 0:
        # A line of blanks is an empty line only if no tab comes before the indentation.
        bad = re.search(rf"(?:\r\n|\r|\n)(?! {{{fmin}}})(?= *\t|[ \t]*[^ \t\r\n])", body)
        if bad:
            p = bad.end()
            while body[p] == " ":
                p += 1
            q = p
            while body[q] in " \t":
                q += 1
            if body[q] not in "\r\n":
                p = q  # a line with content is reported at its content
            if fault is None or j + 1 + p < fault[0]:
                fault = j + 1 + p, "a continuation line is not indented enough"
    return fault


# %25 stays escaped: decoding it would make "%2541" read as the same tag as "%41".
_PCT_ASCII = re.compile(r"%(?!25)([0-7][0-9A-Fa-f])")


def _unpercent(text: str) -> str:
    """Expand escaped ASCII characters; escapes of other bytes and of "%" stay as written."""
    if "%" not in text:
        return text
    return _PCT_ASCII.sub(lambda m: chr(int(m.group(1), 16)), text)


# A global tag is a URI, so it starts with a scheme (YAML 1.2.2 section 6.9.1).
_SCHEME = re.compile(r"[A-Za-z][A-Za-z0-9+.\-]*:").match


TAG_LIMIT_MESSAGE = "the expanded %TAG prefixes exceed the byte limit"


class Extent:
    """The UTF-8 bytes of a document up to an offset, each part counted once: the byte budget
    scales with them, and it is asked again for every tag and alias past the floor."""

    __slots__ = ("bytes", "end", "text")

    def __init__(self, text: str, start: int) -> None:
        self.text = text
        self.end = start
        self.bytes = 0

    def over(self, spent: int, end: int, factor: int, floor: int) -> bool:
        """Whether ``spent`` is past the budget of a document read up to ``end``."""
        if spent <= floor:
            return False
        if end > self.end:
            part = self.text[self.end : end]
            self.bytes += (
                len(part) if part.isascii() else len(part.encode("utf-8", "surrogatepass"))
            )
            self.end = end
        return spent > factor * self.bytes


def _held_bytes(part: str) -> int:
    """The length in bytes of a part of a tag as the tag holds it: escaped ASCII decoded, other
    escapes as written."""
    return len(_unpercent(part).encode("utf-8", "surrogatepass"))


class TagBudget:
    """The tags of a parse written with a ``%TAG`` handle, held to the alias byte budget.

    A prefix is written once and repeated in every tag that uses its handle, so a short input can
    name far more text than it holds. Each use is charged the tag as it is written out, prefix
    and suffix, before the tag is built. ``costs``
    keeps what each tag built was charged, by identity, for readers that also charge aliases;
    ``documents`` keeps, for each document, the length of the prefix of each handle it uses.

    A tag is held to two budgets: that of its own document, and that of everything read of the
    stream so far, since a call that returns a whole stream keeps every document's tags. A budget
    that grows with the input is that of the text read up to the end of the tag itself: not of
    the node it is on, whose end each reader would have to work out alike."""

    __slots__ = (
        "costs", "documents", "extent", "factor", "floor", "sizes", "spent", "stream", "text",
        "total",
    )  # fmt: skip

    def __init__(self, factor: int, floor: int) -> None:
        self.factor = factor
        self.floor = floor
        self.costs: dict[int, tuple[int, str]] = {}
        self.documents: list[dict[str, int]] = []
        # Set by the parse of a text that may declare a handle; until then there is nothing
        # to count, and nothing below is set up.
        self.text: str | None = None

    def reset(self) -> None:
        """A parse of the stream begins (again)."""
        self.costs.clear()
        self.total = 0
        self.stream = Extent(self.text, 0)
        self.start(0)
        self.documents.clear()

    def start(self, off: int) -> None:
        """A document begins at ``off``: its budget is its own."""
        self.spent = 0
        self.sizes: dict[str, int] = {}
        self.documents.append(self.sizes)
        self.extent = Extent(self.text, off)

    def charge(self, s: str, at: int, end: int, name: str, prefix: str, suffix: str) -> int:
        """Count the tag at ``at`` (up to ``end``); returns what was counted."""
        n = self.sizes.get(name)
        if n is None:
            n = self.sizes[name] = len(prefix.encode("utf-8", "surrogatepass"))
        n += _held_bytes(suffix)
        self.spent += n
        self.total += n
        # The stream's count is never the smaller one.
        if self.total > self.floor:
            over = self.extent.over(self.spent, end, self.factor, self.floor)
            if self.stream.over(self.total, end, self.factor, self.floor) or over:
                raise _fail(s, at, TAG_LIMIT_MESSAGE, "limit")
        return n


def _version_number(digits: str) -> int:
    """A part of a ``%YAML`` version. Past 64 bits its size no longer matters, and ``int`` refuses
    very long text."""
    digits = digits.lstrip("0")
    return int(digits or "0") if len(digits) < 20 else 1 << 64


def _resolve_tag(
    s: str,
    j: int,
    handles: dict[str, str] | None,
    flow: bool,
    budget: TagBudget | None = None,
) -> tuple[int, str]:
    """Scan the tag at ``j``; returns the end and the resolved tag."""
    if s.startswith("!<", j):
        a = j + 2
        e = _URI_CHAR(s, a).end()
        if e >= len(s) or s[e] != ">":
            raise _fail(s, e, "a verbatim tag ends with >")
        uri = s[a:e]
        first = uri[:1]
        if not first or not (first.isascii() and (first.isalpha() or first == "!")):
            raise _fail(s, a if first else e, "a verbatim tag is a URI or a local tag")
        if first == "!" and len(uri) == 1:
            raise _fail(s, e, "a verbatim local tag needs a name")
        bad = _BAD_PERCENT.search(uri)
        if bad:
            p = bad.start() + 1
            while p < len(uri) and uri[p] in _HEX and p < bad.start() + 3:
                p += 1
            raise _fail(s, a + p, "a percent escape needs two hexadecimal digits")
        if first != "!" and not _SCHEME(uri):
            raise _fail(s, e, "a verbatim tag is a URI or a local tag")
        return e + 1, _unpercent(uri)
    m = _TAG(s, j)
    assert m is not None
    handle, suffix = m.group(1), m.group(2)
    e = m.end()
    bad = _BAD_PERCENT.search(suffix)
    if bad:
        p = bad.start() + 1
        while p < len(suffix) and suffix[p] in _HEX and p < bad.start() + 3:
            p += 1
        raise _fail(s, e - len(suffix) + p, "a percent escape needs two hexadecimal digits")
    if handle is None and not suffix:
        return e, "!"  # the non-specific tag, which no %TAG directive redefines (6.9.1)
    if not handles and not handle:  # no directive: the two handles every document has
        if handle is None:
            return e, "!" + _unpercent(suffix)
        if not suffix:
            raise _fail(s, e, "a tag with the !! handle needs a name")
        return e, "tag:yaml.org,2002:" + _unpercent(suffix)
    if handle is None:
        name = "!"
        default = "!"
    elif handle == "":
        if not suffix:
            raise _fail(s, e, "a tag with the !! handle needs a name")
        name = "!!"
        default = "tag:yaml.org,2002:"
    else:
        name = f"!{handle}!"
        default = None
        if not suffix:
            raise _fail(s, e, "a tag with a named handle needs a name")
        if not handles or name not in handles:
            raise _fail(s, j, f"the tag handle {name} is not declared")
    prefix = handles.get(name) if handles else None
    if prefix is None:
        return e, default + _unpercent(suffix)
    # A handle a directive declares.
    if budget is None or not suffix:  # "!!x!" and the like were refused above
        return e, prefix + _unpercent(suffix)
    n = budget.charge(s, j, e, name, prefix, suffix)
    tag = prefix + _unpercent(suffix)
    budget.costs[id(tag)] = (n, tag)
    return e, tag


def parse_events(
    s: str, max_depth: int = DEFAULT_MAX_DEPTH, budget: TagBudget | None = None
) -> list[tuple]:
    """Parse decoded text into event tuples.

    Raises ``YAMLError``; the exception's ``raw_events`` holds the tuples read before the error
    (and its ``offset`` the index of the failing character)."""
    if budget is not None and budget.text is None and "%TAG" in s:
        budget.text = s  # offsets are the same in the copies parsed below
    bad = _NONPRINTABLE.search(s)
    if bad is not None and _QUOTED_ONLY(bad.group()):
        return _parse_masked(s, max_depth, budget)
    stop = bad.start() if bad else -1
    at = stop
    message = "character not allowed in a YAML stream"
    marks = 0  # marks that start the line of a fault reported after them
    if "\ufeff" in s:
        strays = _stray_boms(s, stop)
        first = next(strays, None)
        if first is not None:
            if '"' in s or "'" in s:
                events = _parse_quoted_boms(s, max_depth, [first, *strays], budget)
                if events is not None:
                    return events
            stop = at = first[0]
            content = _BOM_THEN_CONTENT(s, stop) if stop == 0 or s[stop - 1] in "\r\n" else None
            if content:
                # The mark may stand on its own here; what follows it is what does not belong.
                at = content.end()
                marks = len(content.group()) - len(content.group().lstrip("\ufeff"))
                message = "only a document marker may follow this line"
    text = s
    if stop >= 0:
        s = s[:stop]
    ev: list[tuple] = [(STREAM_START,)]
    try:
        counting = None if budget is None or budget.text is None else budget
        if counting is not None:
            counting.reset()  # a first try over a masked copy counts for nothing
        _parse(s, ev, max_depth, stop >= 0, counting)
    except YAMLError as exc:
        if stop >= 0 and getattr(exc, "offset", 0) >= stop:
            if at != stop and not _is_complete(s, max_depth):
                at, message, marks = stop, "character not allowed in a YAML stream", 0
            exc = _fail(text, at, message, marks=marks)
        if ev[-1][0] == DOC_START and not ev[-1][3] and not getattr(exc, "keep_doc", False):
            # A document that has not started with a marker has no start before its first node.
            ev.pop()
        exc.raw_events = ev  # type: ignore[attr-defined]
        raise exc from None
    return ev


def _is_complete(s: str, max_depth: int) -> bool:
    """Whether ``s`` is a stream as it stands, nothing in it left open."""
    try:
        _parse(s, [(STREAM_START,)], max_depth, False, marks={})
    except YAMLError:
        return False
    return True


# Characters only a quoted scalar may hold: it takes every character from U+0020 up (section 5.1),
# where the rest of the stream takes printable ones.
_QUOTED_ONLY_CHARS = "[\x7f-\x84\x86-\x9f\ufffe\uffff]"
_QUOTED_ONLY = re.compile(_QUOTED_ONLY_CHARS).fullmatch
_QUOTED_ONLY_ALL = re.compile(_QUOTED_ONLY_CHARS)


def _parse_masked(s: str, max_depth: int, budget: TagBudget | None) -> list[tuple]:
    """Parse a stream that holds characters only quoted scalars may hold.

    They are swapped for stand-ins the parser accepts anywhere, then checked: one outside a
    quoted scalar is an error, and in the scalars they are put back. A stand-in is a character
    the text does not contain, so nothing real is confused with one."""
    found = sorted({m.group() for m in _QUOTED_ONLY_ALL.finditer(s)})
    stand: dict[str, str] = {}
    code = 0xF0000
    for ch in found:
        while chr(code) in s:
            code += 1
        stand[ch] = chr(code)
        code += 1
    masked = s.translate({ord(c): r for c, r in stand.items()})
    back = {ord(r): c for c, r in stand.items()}
    positions = [m.start() for m in _QUOTED_ONLY_ALL.finditer(s)]
    try:
        events = parse_events(masked, max_depth, budget)
        err = None
    except YAMLError as exc:
        err = exc
        events = exc.__dict__.pop("raw_events", [])
    # The first masked character outside every quoted scalar read so far.
    spans = sorted((e[2], e[3]) for e in events if e[0] == SCALAR and e[6] in "'\"")
    starts = [a for a, _ in spans]
    limit = getattr(err, "offset", len(s)) if err is not None else len(s)
    for p in positions:
        if p >= limit:
            break
        k = bisect_right(starts, p) - 1
        if k < 0 or p >= spans[k][1]:
            raise _fail(s, p, "character not allowed in a YAML stream")
    if err is not None:
        err.raw_events = [_unmask(e, back) for e in events]  # type: ignore[attr-defined]
        raise err
    return [_unmask(e, back) for e in events]


# Marks, white space, then something that is not a comment.
_BOM_THEN_CONTENT = re.compile("\ufeff+[ \t]+(?=[^ \t\r\n#])").match


def _parse_quoted_boms(
    s: str, max_depth: int, strays: list[tuple[int, int]], budget: TagBudget | None
) -> list[tuple] | None:
    """Parse a stream with byte order marks that begin no document, which a quoted scalar may
    hold, inside a line or at the start of a continuation line.

    They are swapped for a stand-in, as above. None when the first of them is not in a quoted
    scalar: the caller then reads the text as it is and reports the mark."""
    code = 0xF0000
    while chr(code) in s:
        code += 1
    stand = chr(code)

    def mask(runs: list[tuple[int, int]]) -> str:
        parts = []
        last = 0
        for a, b in runs:
            parts += (s[last:a], stand * (b - a))
            last = b
        parts.append(s[last:])
        return "".join(parts)

    try:
        events = parse_events(mask(strays), max_depth, budget)
        err = None
    except YAMLError as exc:
        err = exc
        events = exc.__dict__.pop("raw_events", [])
    spans = sorted((e[2], e[3]) for e in events if e[0] == SCALAR and e[6] in "'\"")
    quote_at = getattr(err, "quote_at", None)
    if quote_at is not None:
        spans.append((quote_at, len(s)))  # the scalar that failed is quoted text too
    starts = [a for a, _ in spans]
    limit = getattr(err, "offset", len(s)) if err is not None else len(s)
    inside = []
    outside = False
    for a, b in strays:
        if a > limit:
            break
        k = bisect_right(starts, a) - 1
        if k < 0 or a >= spans[k][1]:
            outside = True
        else:
            inside.append((a, b))
    back = {code: "\ufeff"}
    if outside:
        if not inside:
            return None
        # Read again with only the quoted ones replaced: the others are judged as they are.
        try:
            events = parse_events(mask(inside), max_depth, budget)
            err = None
        except YAMLError as exc:
            err = exc
            events = exc.__dict__.pop("raw_events", [])
    if err is not None:
        err.raw_events = [_unmask(e, back) for e in events]  # type: ignore[attr-defined]
        raise err
    return [_unmask(e, back) for e in events]


def _unmask(e: tuple, back: dict[int, str]) -> tuple:
    if e[0] == SCALAR and e[6] in "'\"":
        return (*e[:7], e[7].translate(back))
    return e


def _stray_boms(s: str, stop: int) -> Iterator[tuple[int, int]]:
    """The runs of byte order marks before ``stop`` that are not at the start of a document.

    Any number of marks may open a document prefix (a run of them is a run of prefixes), so a
    mark is judged by where its run starts and what follows the run."""
    pos = s.find("\ufeff")
    # Text up to here is known to be prefix lines only (blank, comment, mark): the stream start,
    # or what follows a document end marker.
    prefix_end = -1
    starts: list[int] | None = None
    while pos >= 0 and (stop < 0 or pos < stop):
        start = pos
        while start > 0 and s[start - 1] == "\ufeff":
            start -= 1
        end = pos + 1
        while s.startswith("\ufeff", end):
            end += 1
        ok = in_prefix = False
        if start == 0:
            ok = in_prefix = True  # the first prefix of the stream
        elif s[start - 1] in "\r\n":
            # A mark may begin a document marker line or a comment line; after a document
            # end marker, or in a prefix that holds only comments, it may begin anything.
            if starts is None:
                starts = [m.end() for m in _BREAK.finditer(s)]
            in_prefix = _in_prefix(s, start, prefix_end, starts)
            ok = in_prefix or bool(_BOM_LINE(s, end))
        if not ok:
            yield pos, end
        if in_prefix and _BOM_LINE(s, end) and not s.startswith(("---", "..."), end):
            prefix_end = _BOM_LINE(s, end).end()
        pos = s.find("\ufeff", end)


def _in_prefix(s: str, start: int, known: int, starts: list[int]) -> bool:
    """Whether the lines before ``start`` (a line start) are all prefix lines of one document
    prefix: back to the stream start or a document end marker, or to text already known to be.
    ``starts`` holds the index after each line break of ``s``."""
    p = start
    i = bisect_left(starts, p)
    while p > 0:
        if p <= known:
            return True
        q = starts[i - 1] if i > 0 else 0
        e = p - 2 if p >= 2 and s.startswith("\r\n", p - 2) else p - 1  # without the break
        if _END_LINE(s, q, e):
            return True
        if not _PREFIX_LINE(s, q, e):
            return False
        p = q
        i -= 1
    return True


def _too_deep_as_a_key(ev: list[tuple], start: int, depth: int, max_depth: int) -> bool:
    """Whether the collection at ``ev[start]``, found to be a key only after it was read, goes
    past the depth limit now that a mapping ``depth`` levels deep holds it. Keys are at most
    1024 characters long, so the walk is short."""
    for e in islice(ev, start, None):
        k = e[0]
        if k in (SEQ_START, MAP_START):
            depth += 1
            if depth > max_depth:
                return True
        elif k in (SEQ_END, MAP_END):
            depth -= 1
    return False


def _parse(  # noqa: C901
    s: str,
    ev: list[tuple],
    max_depth: int,
    truncated: bool,
    budget: TagBudget | None = None,
    marks: dict[int, int] | None = None,
) -> None:
    n = len(s)
    app = ev.append
    skip = _SKIP
    i = 0
    ls = 0
    last_end = 0
    handles: dict[str, str] | None = None
    anchors: set[str] = set()

    def fail(off: int, message: str, category: str = "syntax") -> YAMLError:
        return _fail(s, off, message, category)

    def eof() -> YAMLError:
        return _fail(s, n, "flow collection is not closed")

    # -- flow collections ---------------------------------------------------------------
    def plain_line(k: int) -> int:
        """The end of the run of plain scalar text (flow context) starting at ``k``."""
        e = _RUN_F(s, k).end()
        while e < n:
            ch = s[e]
            if ch == ":":
                if e + 1 >= n or s[e + 1] in " \t\r\n,[]{}":
                    break
                e = _RUN_F(s, e + 1).end()
            elif ch == "#":
                if s[e - 1] in " \t":
                    break
                e = _RUN_F(s, e + 1).end()
            else:
                break
        return e

    def plain_flow(j: int, fmin: int, no_colon: bool) -> tuple[int, str]:
        """A plain scalar inside a flow collection starting at ``j``; returns end and value."""
        e = plain_line(j)
        end = e
        while s[end - 1] in " \t":
            end -= 1
        multi = False
        while e < n and s[e] in "\r\n":
            m2 = _CONT(s, end)
            k = m2.end()
            if k >= n:
                break
            c3 = s[k]
            if (
                len(m2.group(1)) < fmin
                or c3 in "#,[]{}\ufeff"
                or (c3 == ":" and (k + 1 >= n or s[k + 1] in " \t\r\n,[]{}"))
                or (k == m2.start(1) and _marker_at(s, k))
                or (fmin and _tab_gap(s, e, k, fmin))
            ):
                break
            e = plain_line(k)
            if no_colon and e < n and s[e] == ":" and (e + 1 >= n or s[e + 1] in " \t\r\n,[]{}"):
                raise fail(e + 1, "a plain scalar cannot contain : followed by a space")
            end = e
            while s[end - 1] in " \t":
                end -= 1
            multi = True
        val = s[j:end]
        if multi:
            val = _FOLD.sub(_fold_repl, val)
        return end, val

    def flow(j: int, pstart: int, anchor, tag, fmin: int, base_depth: int) -> int:  # noqa: C901
        """Parse the flow collection at ``j``; returns the index after its closing bracket.

        Frame kinds: 0 sequence, 1 mapping, 2 single pair inside a sequence. States: 0 an
        entry is expected, 1 a key (or sequence item) is complete, 2 the ``:`` was read,
        3 the value is complete, 4 the ``?`` was read."""
        nonlocal last_end
        kinds: list[int] = []
        sts: list[int] = []
        items: list = []
        prev_json = False
        start = j
        c = s[j]
        app((SEQ_START if c == "[" else MAP_START, pstart, j, anchor, tag, True))
        if anchor is not None:
            anchors.add(anchor)
        kinds.append(0 if c == "[" else 1)
        sts.append(0)
        items.append(None)
        if base_depth + 1 > max_depth:
            raise fail(j, "collections are nested too deeply", "limit")
        j += 1
        while True:
            m = skip(s, j)
            j = m.end()
            if m.lastindex:
                if j >= n:
                    raise eof()
                col = len(m.group(1))
                if col < fmin:
                    raise fail(j, "a flow continuation line is not indented enough")
                if col == 0 and _marker_at(s, j):
                    raise fail(j, "document marker inside a flow collection")
            if j >= n:
                raise eof()
            c = s[j]
            k = kinds[-1]
            st = sts[-1]
            if c == "," or c == "]" or c == "}":
                if k == 2:
                    if st == 4:
                        app((SCALAR, j, j, j, None, None, ":", ""))
                    if st != 3:
                        app((SCALAR, j, j, j, None, None, ":", ""))
                    app((MAP_END, j))
                    kinds.pop()
                    sts.pop()
                    items.pop()
                    k = 0
                    st = 1
                if c == ",":
                    if st == 0:
                        raise fail(j, "empty entry in a flow collection")
                    if k == 1:
                        if st == 4:
                            app((SCALAR, j, j, j, None, None, ":", ""))
                        if st != 3:
                            app((SCALAR, j, j, j, None, None, ":", ""))
                    sts[-1] = 0
                    j += 1
                    continue
                if (c == "]") != (k == 0):
                    raise fail(j, "mismatched flow collection brackets")
                if k == 1:
                    if st == 4:
                        app((SCALAR, j, j, j, None, None, ":", ""))
                    if st == 4 or st == 1 or st == 2:
                        app((SCALAR, j, j, j, None, None, ":", ""))
                if len(kinds) == 1:
                    kk = _INLINE(s, j + 1).end()
                    if (
                        kk < n
                        and s[kk] == ":"
                        and (kk + 1 >= n or s[kk + 1] in _WS)
                        and (s.find("\n", start, j) >= 0 or s.find("\r", start, j) >= 0)
                    ):
                        raise fail(kk, "an implicit key must be on one line")
                app((SEQ_END if k == 0 else MAP_END, j))
                kinds.pop()
                sts.pop()
                items.pop()
                j += 1
                last_end = j
                if not kinds:
                    return j
                prev_json = True
                sts[-1] = 1 if sts[-1] == 0 or sts[-1] == 4 else 3
                continue
            if c == ":":
                nx = s[j + 1] if j + 1 < n else " "
                json_key = prev_json and st == 1
                if nx in " \t\r\n,[]{}" or json_key:
                    if k == 0:
                        if st == 1:
                            idx, pos = items[-1]
                            if s.find("\n", pos, j) >= 0 or s.find("\r", pos, j) >= 0:
                                raise fail(j, "an implicit key must be on one line")
                            if j - pos > 1024:
                                raise fail(j + 1, "an implicit key is longer than 1024 characters")
                            ev.insert(idx, (MAP_START, pos, pos, None, None, True))
                        elif st == 0:
                            app((MAP_START, j, j, None, None, True))
                            app((SCALAR, j, j, j, None, None, ":", ""))
                        else:
                            raise fail(j, "unexpected value indicator")
                        sts[-1] = 1
                        kinds.append(2)
                        sts.append(2)
                        items.append(None)
                        depth = base_depth + len(kinds)
                        if depth > max_depth or (
                            st == 1 and _too_deep_as_a_key(ev, idx + 1, depth, max_depth)
                        ):
                            raise fail(j, "collections are nested too deeply", "limit")
                    else:
                        if st == 0 or st == 4:
                            app((SCALAR, j, j, j, None, None, ":", ""))
                        elif st != 1:
                            raise fail(j, "unexpected value indicator")
                        sts[-1] = 2
                    if not json_key and nx in "[{":
                        raise fail(j + 1, "a value indicator needs a space before a collection")
                    prev_json = False
                    j += 1
                    continue
            elif c == "?" and (j + 1 >= n or s[j + 1] in " \t\r\n,[]{}"):
                # White space follows the indicator (productions 142 and 150), and a flow
                # indicator cannot start a plain scalar with it (126).
                if j + 1 < n and s[j + 1] in ",[]{}":
                    raise fail(j + 1, "an explicit key indicator needs a space after it")
                if k == 0 and st == 0:
                    app((MAP_START, j, j, None, None, True))
                    sts[-1] = 1
                    kinds.append(2)
                    sts.append(4)
                    items.append(None)
                    if base_depth + len(kinds) > max_depth:
                        raise fail(j, "collections are nested too deeply", "limit")
                elif k == 1 and st == 0:
                    sts[-1] = 4
                else:
                    raise fail(j, "unexpected explicit key indicator")
                if marks is not None:
                    marks[len(ev)] = j + 1
                j += 1
                prev_json = False
                continue
            # -- a node
            if k == 0:
                if st != 0:
                    raise fail(j, "expected , or ] in a flow sequence")
                items[-1] = (len(ev), j)
            elif st == 1 or st == 3:
                raise fail(j, "expected , or } in a flow mapping")
            pstart = j
            anchor = tag = None
            if c == "&" or c == "!":
                while True:
                    if c == "&":
                        if anchor is not None:
                            raise fail(j, "a node has one anchor")
                        am = _ANCHOR(s, j + 1)
                        if am is None:
                            raise fail(j + 1, "an anchor needs a name")
                        anchor = am.group()
                        j = am.end()
                    else:
                        if tag is not None:
                            raise fail(j, "a node has one tag")
                        j, tag = _resolve_tag(s, j, handles, True, budget)
                    if j < n and s[j] not in " \t\r\n,]}":
                        raise fail(j, "a node property must be followed by a space")
                    m = skip(s, j)
                    pend = j
                    j = m.end()
                    if m.lastindex and j < n:
                        col = len(m.group(1))
                        if col < fmin:
                            raise fail(j, "a flow continuation line is not indented enough")
                        if col == 0 and _marker_at(s, j):
                            raise fail(j, "document marker inside a flow collection")
                    if j >= n:
                        raise eof()
                    c = s[j]
                    if c != "&" and c != "!":
                        break
                if c in ",]}" or (c == ":" and (j + 1 >= n or s[j + 1] in " \t\r\n,[]{}")):
                    app((SCALAR, pstart, pend, pend, anchor, tag, ":", ""))
                    if anchor is not None:
                        anchors.add(anchor)
                    prev_json = False
                    last_end = pend
                    sts[-1] = 1 if st == 0 or st == 4 else 3
                    continue
            if c == "[" or c == "{":
                if base_depth + len(kinds) + 1 > max_depth:
                    raise fail(j, "collections are nested too deeply", "limit")
                app((SEQ_START if c == "[" else MAP_START, pstart, j, anchor, tag, True))
                if anchor is not None:
                    anchors.add(anchor)
                kinds.append(0 if c == "[" else 1)
                sts.append(0)
                items.append(None)
                j += 1
                continue
            if c == "*":
                if anchor is not None or tag is not None:
                    raise fail(j, "an alias has no properties")
                am = _ANCHOR(s, j + 1)
                if am is None:
                    raise fail(j + 1, "an alias needs a name")
                name = am.group()
                if name not in anchors:
                    raise fail(j, f"alias *{name} has no anchor")
                a = j
                j = am.end()
                app((ALIAS, a, j, name))
                prev_json = False
            elif c == '"' or c == "'":
                a = j
                j, val, _ = _quoted(s, j, n, fmin)
                app((SCALAR, pstart, a, j, anchor, tag, c, val))
                prev_json = True
            else:
                if c == "\ufeff":
                    raise fail(j, "a byte order mark may appear only at the start of a document")
                if c in _INDICATORS or (c in "-?:" and (j + 1 >= n or s[j + 1] in " \t\r\n,[]{}")):
                    raise fail(j, "this character cannot start a plain scalar")
                a = j
                j, val = plain_flow(j, fmin, k == 0 or st == 2)
                app((SCALAR, pstart, a, j, anchor, tag, ":", val))
                prev_json = False
            if anchor is not None:
                anchors.add(anchor)
            last_end = j
            sts[-1] = 1 if st == 0 or st == 4 else 3

    # -- documents ----------------------------------------------------------------------
    while True:
        # Between documents: comments, blank lines, directives, the start marker.
        version = None
        tags: dict[str, str] | None = None
        saw_directive = False
        explicit = False
        while True:
            m = skip(s, i)
            j = m.end()
            if m.lastindex:
                ls = m.end(1) - len(m.group(1))
                # A tab before a marker or a directive keeps it off the margin.
                col = j - ls
            else:
                col = j - ls
            if j < n and s[j] == "\ufeff" and col == 0:
                # A byte order mark begins a document prefix; what follows is at column 0.
                # Directives are followed by their document, not by a new prefix (production
                # 209).
                if saw_directive:
                    message = "a byte order mark may appear only at the start of a document prefix"
                    raise fail(j, message)
                i = ls = j + 1
                continue
            if j >= n:
                break
            c = s[j]
            if col == 0 and c == "%":
                dm = _DIRECTIVE(s, j)
                if dm is None:
                    raise fail(j + 1, "a directive needs a name")
                name, rest = dm.group(1), dm.group(2)
                rest = re.split(r"[ \t]#", rest, maxsplit=1)[0]
                if name == "YAML":
                    parts = _PARAMS(rest)
                    if version is not None:
                        raise fail(j, "a document has one %YAML directive")
                    mv = re.fullmatch(r"([0-9]+)\.([0-9]+)", parts[0]) if len(parts) == 1 else None
                    if mv is None or rest[:1] not in " \t":
                        raise fail(j, "malformed %YAML directive")
                    version = (_version_number(mv.group(1)), _version_number(mv.group(2)))
                    if version[0] != 1:
                        raise fail(j, "only YAML 1.x documents are supported")
                elif name == "TAG":
                    parts = _PARAMS(rest)
                    if (
                        len(parts) != 2
                        or not re.fullmatch(r"!(?:[0-9A-Za-z-]*!)?", parts[0])
                        or rest[:1] not in " \t"
                        or not _TAG_PREFIX(parts[1])
                    ):
                        raise fail(j, "malformed %TAG directive")
                    tags = tags or {}
                    if parts[0] in tags:
                        raise fail(j, f"the tag handle {parts[0]} is declared twice")
                    # A reading made again for an error report builds no tag text: the first
                    # one counted it, and may have stopped short of what is read here.
                    tags[parts[0]] = _unpercent(parts[1]) if marks is None else "!"
                saw_directive = True
                i = dm.end()
                continue
            break
        if j >= n:
            if saw_directive:
                raise fail(n, "a directive needs a document")
            break
        c = s[j]
        if col == 0 and _marker_at(s, j) and s[j] == "-":
            explicit = True
            i = j + 3
            handles = tags
            app((DOC_START, j, j + 3, True, version, tags))
            if budget is not None:
                budget.start(j)
        elif col == 0 and _marker_at(s, j):  # "..." with no document
            if saw_directive:
                raise fail(j, "a directive needs a document start marker")
            i = j + 3
            m = skip(s, i)
            if m.end() < n and not m.lastindex:
                raise fail(m.end(), "unexpected text after a document end marker")
            continue
        else:
            if saw_directive:
                raise fail(j, "a directive needs a document start marker")
            handles = None
            app((DOC_START, j, j, False, None, None))
            if budget is not None:
                budget.start(j)
        anchors = set()
        last_end = j
        kinds: list[int] = []  # 0 sequence, 1 mapping
        inds: list[int] = []
        sts: list[int] = []
        need = True
        pi = -1
        inline_ok = not explicit
        same_ok = False
        mk = False
        plain_open = False
        ended = False  # the document ended before the text did
        while True:
            m = skip(s, i)
            j = m.end()
            if m.lastindex:
                col = len(m.group(1))
                ls = m.end(1) - col
                nl = True
                tab = j > m.end(1)
            else:
                col = j - ls
                nl = i == ls
                tab = nl and j > i and "\t" in s[i:j]
            if j >= n:
                if truncated:
                    raise eof()
                break
            c = s[j]
            if nl and col == 0 and not tab:
                if c == "\ufeff":
                    k = j + 1
                    while k < n and s[k] == "\ufeff":
                        k += 1
                    if _marker_at(s, k):
                        j = k
                        c = s[j]
                    elif _BOM_LINE(s, k):
                        # A blank or comment line that starts with a mark belongs to the stream,
                        # not to this document, even one no marker has closed: the document is
                        # complete, and only such lines and markers may follow.
                        q = _PREFIX_LINES(s, j).end()
                        if q < n and not (s[q - 1] in "\r\n\ufeff" and _marker_at(s, q)):
                            raise fail(q, "only a document marker may follow this line")
                        ended = True
                        break
                    else:
                        raise fail(j, "a byte order mark cannot appear here")
                if (c == "-" or c == ".") and _marker_at(s, j):
                    ended = True
                    break
            if need:
                # ---- a node is expected -------------------------------------------------
                if (
                    nl
                    and col <= pi
                    and not (same_ok and col == pi and c == "-" and (j + 1 >= n or s[j + 1] in _WS))
                ):
                    if tab:
                        raise fail(j, "a tab cannot indent a block collection")
                    if same_ok and (c == "&" or c == "!") and _PROPS_SEQ(s, j):
                        raise fail(j, "the properties of a sequence must be indented")
                    app((SCALAR, j, j, j, None, None, ":", ""))
                    need = False
                    mk = False
                    plain_open = False
                    continue
                pstart = gstart = j
                gcol = col
                anchor: str | None = None
                tag: str | None = None
                oa: str | None = None
                ot: str | None = None
                props_nl = False
                first_end = -1
                cnl = nl
                ctab = tab
                sep_tab = not nl and "\t" in s[i:j]
                if c == "&" or c == "!":
                    alone = False
                    while True:
                        if c == "&":
                            if anchor is not None:
                                raise fail(j, "a node has one anchor")
                            am = _ANCHOR(s, j + 1)
                            if am is None:
                                raise fail(j + 1, "an anchor needs a name")
                            anchor = am.group()
                            j = am.end()
                        else:
                            if tag is not None:
                                raise fail(j, "a node has one tag")
                            j, tag = _resolve_tag(s, j, handles, False, budget)
                        if j < n and s[j] not in _WS:
                            raise fail(j, "a node property must be followed by a space")
                        pend = j
                        m = skip(s, j)
                        j = m.end()
                        if m.lastindex:
                            col = len(m.group(1))
                            ls = m.end(1) - col
                            ctab = j > m.end(1)
                            # The tab before the properties does not indent what follows.
                            sep_tab = False
                            props_nl = True
                            if (
                                j >= n
                                or (col == 0 and (s[j] == "\ufeff" or _marker_at(s, j)))
                                or (
                                    col <= pi
                                    and not (
                                        same_ok
                                        and col == pi
                                        and s[j] == "-"
                                        and (j + 1 >= n or s[j + 1] in _WS)
                                    )
                                )
                            ):
                                alone = True
                                break
                            c = s[j]
                            if c == "&" or c == "!":
                                # More properties on a new line: the earlier ones belong to a
                                # block collection that starts with this node.
                                if oa is not None or ot is not None:
                                    raise fail(j, "too many property lines")
                                oa, ot = anchor, tag
                                first_end = pend
                                anchor = tag = None
                                gstart = j
                                gcol = col
                                cnl = True
                                props_nl = False
                                continue
                            break
                        col = j - ls
                        if j >= n:
                            alone = True
                            break
                        c = s[j]
                        if c != "&" and c != "!":
                            break
                    two = oa is not None or ot is not None
                    if two and (props_nl or alone):
                        anchor, tag = _merge(s, oa, ot, anchor, tag, gstart)
                        oa = ot = None
                        two = False
                    cnl = cnl or props_nl
                    if mk and props_nl and not alone:
                        raise fail(
                            first_end if first_end >= 0 else pend,
                            "the properties of a mapping key are on its line",
                        )
                    if alone:
                        if mk:
                            raise fail(pend, "a mapping key needs a colon")
                        # Properties with no node after them: an empty node carries them.
                        app((SCALAR, pstart, pend, pend, anchor, tag, ":", ""))
                        if anchor is not None:
                            anchors.add(anchor)
                        last_end = pend
                        need = False
                        mk = False
                        plain_open = False
                        i = pend
                        continue
                else:
                    two = False
                inner = anchor is not None or tag is not None
                has_props = inner or two
                ws_next = j + 1 >= n or s[j + 1] in _WS
                # ---- block structure indicators
                if c == "-" and ws_next:
                    if mk:
                        raise fail(j + 1, "a sequence entry cannot start here")
                    if two:
                        anchor, tag = _merge(s, oa, ot, anchor, tag, gstart)
                    if (not cnl and not inline_ok) or (has_props and not props_nl):
                        raise fail(j, "a block sequence cannot start here")
                    if ctab or sep_tab:
                        raise fail(j, "a tab cannot indent a block collection")
                    if len(kinds) >= max_depth:
                        raise fail(j, "collections are nested too deeply", "limit")
                    app((SEQ_START, pstart, j, anchor, tag, False))
                    if anchor is not None:
                        anchors.add(anchor)
                    kinds.append(0)
                    inds.append(col)
                    sts.append(0)
                    i = j + 1
                    pi = col
                    inline_ok = True
                    same_ok = False
                    continue
                if (c == "?" or c == ":") and ws_next:
                    if (not cnl and not inline_ok) or (has_props and not props_nl and c == "?"):
                        raise fail(j, "a block mapping entry cannot start here")
                    if ctab or sep_tab:
                        raise fail(j, "a tab cannot indent a block collection")
                    if len(kinds) >= max_depth:
                        raise fail(j, "collections are nested too deeply", "limit")
                    if c == "?":
                        if two:
                            anchor, tag = _merge(s, oa, ot, anchor, tag, gstart)
                        app((MAP_START, pstart, j, anchor, tag, False))
                        if anchor is not None:
                            anchors.add(anchor)
                        kinds.append(1)
                        inds.append(col)
                        sts.append(1)
                        if marks is not None:
                            marks[len(ev)] = j + 1
                        i = j + 1
                        pi = col
                        inline_ok = True
                        same_ok = True
                    else:
                        if two:
                            ma, mt, ka, kt, kps, kcol = oa, ot, anchor, tag, gstart, gcol
                        elif props_nl:
                            ma, mt, ka, kt, kps, kcol = anchor, tag, None, None, j, col
                        else:
                            ma, mt, ka, kt, kps, kcol = None, None, anchor, tag, pstart, gcol
                        if mk:
                            # A key with properties but no text, in the mapping that is open.
                            if props_nl or not (kinds and kinds[-1] == 1 and inds[-1] == kcol):
                                raise fail(j, "a mapping key is expected")
                        else:
                            app((MAP_START, pstart, kps, ma, mt, False))
                            kinds.append(1)
                            inds.append(kcol)
                            sts.append(0)
                        app((SCALAR, kps, j, j, ka, kt, ":", ""))
                        for nm in (ma, ka):
                            if nm is not None:
                                anchors.add(nm)
                        i = j + 1
                        pi = kcol
                        inline_ok = False
                        same_ok = True
                    mk = False
                    continue
                # ---- a scalar, alias or flow collection, possibly an implicit key
                multi = False
                if c == "[" or c == "{":
                    ev_idx = len(ev)
                    fstart = j
                    e = flow(j, gstart, anchor, tag, pi + 1, len(kinds))
                    multi = s.find("\n", j, e) >= 0 or s.find("\r", j, e) >= 0
                    if multi:
                        ls = _last_line_start(s, j, e, ls)
                    k = _INLINE(s, e).end()
                    if k < n and s[k] == ":" and (k + 1 >= n or s[k + 1] in _WS):
                        if multi:
                            raise fail(k, "an implicit key must be on one line")
                        if not cnl and not inline_ok:
                            raise fail(k, "a block mapping cannot start here")
                        if ctab or sep_tab:
                            raise fail(k, "a tab cannot indent a block collection")
                        if two:
                            ma, mt, ka, kt, kps, kcol = oa, ot, anchor, tag, gstart, gcol
                        elif props_nl:
                            ma, mt, ka, kt, kps, kcol = anchor, tag, None, None, j, col
                        else:
                            ma, mt, ka, kt, kps, kcol = None, None, anchor, tag, pstart, gcol
                        ev[ev_idx] = (ev[ev_idx][0], kps, j, ka, kt, True)
                        if k - kps > 1024:  # the key's tag and anchor are part of it
                            raise fail(k + 1, "an implicit key is longer than 1024 characters")
                        if mk:
                            # The next entry of the open mapping, as for a scalar key.
                            if props_nl or not (kinds and kinds[-1] == 1 and inds[-1] == kcol):
                                raise fail(j, "a mapping key is expected")
                        else:
                            if len(kinds) >= max_depth:
                                raise fail(j, "collections are nested too deeply", "limit")
                            ev.insert(ev_idx, (MAP_START, pstart, kps, ma, mt, False))
                            kinds.append(1)
                            inds.append(kcol)
                            sts.append(0)
                            if _too_deep_as_a_key(ev, ev_idx + 1, len(kinds), max_depth):
                                raise fail(j, "collections are nested too deeply", "limit")
                        mk = False
                        last_end = e
                        i = k + 1
                        pi = kcol
                        inline_ok = False
                        same_ok = True
                        continue
                    if mk:
                        raise fail(j, "a mapping key is expected")
                    if two:
                        ma, mt = _merge(s, oa, ot, anchor, tag, gstart)
                        ev[ev_idx] = (ev[ev_idx][0], pstart, fstart, ma, mt, True)
                        if ma is not None:
                            anchors.add(ma)
                    last_end = e
                    need = False
                    plain_open = False
                    i = e
                    continue
                if c == "|" or c == ">":
                    if mk:
                        raise fail(j, "a mapping key is expected")
                    if two:
                        anchor, tag = _merge(s, oa, ot, anchor, tag, gstart)
                    a = j
                    e, text = _block_scalar(s, j, n, pi)
                    app((SCALAR, pstart, a, e, anchor, tag, c, text))
                    if anchor is not None:
                        anchors.add(anchor)
                    ls = _last_line_start(s, a, e, ls)
                    last_end = e
                    need = False
                    plain_open = False
                    i = e
                    continue
                a = j
                node: tuple | None = None
                val: str | None = None
                if c == "*":
                    if (inner and not props_nl) or two:
                        raise fail(pstart, "an alias has no properties")
                    am = _ANCHOR(s, j + 1)
                    if am is None:
                        raise fail(j + 1, "an alias needs a name")
                    name = am.group()
                    if name not in anchors:
                        raise fail(j, f"alias *{name} has no anchor")
                    e = am.end()
                    node = (ALIAS, j, e, name)
                    style = ""
                    k = _INLINE(s, e).end()
                elif c == '"' or c == "'":
                    e, val, multi = _quoted(s, j, n, pi + 1)
                    style = c
                    k = _INLINE(s, e).end()
                else:
                    if c in _INDICATORS:
                        raise fail(j, "this character cannot start a plain scalar")
                    e = _RUN_B(s, j).end()
                    while e < n:
                        ch = s[e]
                        if ch == ":":
                            if e + 1 >= n or s[e + 1] in _WS:
                                break
                            e = _RUN_B(s, e + 1).end()
                        elif ch == "#":
                            if s[e - 1] in " \t":
                                break
                            e = _RUN_B(s, e + 1).end()
                        else:
                            break
                    style = ":"
                    k = e  # a key's colon follows directly (blanks are inside the run)
                    end = e
                    while s[end - 1] in " \t":
                        end -= 1
                    e = end
                if k < n and s[k] == ":" and (k + 1 >= n or s[k + 1] in _WS):
                    # ---- an implicit key
                    if two:
                        ma, mt, ka, kt, kps, kcol = oa, ot, anchor, tag, gstart, gcol
                    elif props_nl:
                        ma, mt, ka, kt, kps, kcol = anchor, tag, None, None, a, col
                    else:
                        ma, mt, ka, kt, kps, kcol = None, None, anchor, tag, pstart, gcol
                    if node is not None and (ka is not None or kt is not None):
                        raise fail(pstart, "an alias has no properties")
                    if node is not None:
                        kev = node
                    else:
                        if val is None:
                            val = s[a:e]
                        kev = (SCALAR, kps, a, e, ka, kt, style, val)
                    if not cnl and not inline_ok:
                        if style == "'" or style == '"':
                            app(kev)
                        # A plain scalar, after ": " or "---", may go on up to its colon, so the
                        # fault is past it; a quoted one faults at the colon, an alias at itself.
                        at = k + 1
                        if style == "'" or style == '"':
                            at = k
                        elif not style:
                            at = a
                        raise fail(at, "a block mapping cannot start here")
                    if multi:
                        raise fail(k, "an implicit key must be on one line")
                    if k - kps > 1024:  # the key's tag and anchor are part of it
                        raise fail(k + 1, "an implicit key is longer than 1024 characters")
                    if ctab or sep_tab:
                        # The same: a tab may lead a scalar, but it indents no mapping.
                        at = k if style == "'" or style == '"' else k + 1 if style == ":" else kps
                        raise fail(at, "a tab cannot indent a block collection")
                    if mk:
                        if two:
                            # Properties alone on an earlier line would belong to a new mapping,
                            # and this key continues the open one.
                            raise fail(first_end, "the properties of a mapping key are on its line")
                        if props_nl or not (kinds and kinds[-1] == 1 and inds[-1] == kcol):
                            raise fail(j, "unexpected indentation")
                    else:
                        if len(kinds) >= max_depth:
                            raise fail(j, "collections are nested too deeply", "limit")
                        app((MAP_START, pstart, kps, ma, mt, False))
                        kinds.append(1)
                        inds.append(kcol)
                        sts.append(0)
                    app(kev)
                    for nm in (ma, ka):
                        if nm is not None:
                            anchors.add(nm)
                    last_end = e
                    i = k + 1
                    pi = kcol
                    inline_ok = False
                    same_ok = True
                    mk = False
                    plain_open = False
                    continue
                # ---- not a key
                if mk:
                    raise fail(
                        _line_end(s, e) if style == ":" else e, "a mapping key needs a colon"
                    )
                if two:
                    anchor, tag = _merge(s, oa, ot, anchor, tag, gstart)
                if node is not None:
                    if anchor is not None or tag is not None:
                        raise fail(pstart, "an alias has no properties")
                    app(node)
                    last_end = e
                    i = e
                    need = False
                    plain_open = False
                    continue
                if style == ":":
                    # Continuation lines of a plain scalar.
                    plain_open = True
                    cmin = pi + 1
                    if k < n and s[k] == "#":
                        plain_open = False
                    elif k < n and s[k] in "\r\n":
                        while True:
                            m2 = _CONT(s, e)
                            nk = m2.end()
                            if nk >= n:
                                break
                            ind = len(m2.group(1))
                            c3 = s[nk]
                            if (
                                ind < cmin
                                or c3 == "#"
                                # A tab keeps "---" off the margin: it is text there.
                                or (ind == 0 and nk == m2.start(1) and _marker_at(s, nk))
                                or c3 == "\ufeff"
                                or (cmin and _tab_gap(s, e, nk, cmin))
                                or (c3 == ":" and (nk + 1 >= n or s[nk + 1] in _WS))
                            ):
                                break
                            e2 = _RUN_B(s, nk).end()
                            while e2 < n:
                                ch = s[e2]
                                if ch == ":":
                                    if e2 + 1 >= n or s[e2 + 1] in _WS:
                                        err = fail(e2 + 1, "a mapping key cannot span lines")
                                        err.keep_doc = True  # type: ignore[attr-defined]
                                        raise err
                                    e2 = _RUN_B(s, e2 + 1).end()
                                elif ch == "#":
                                    if s[e2 - 1] in " \t":
                                        break
                                    e2 = _RUN_B(s, e2 + 1).end()
                                else:
                                    break
                            multi = True
                            end = e2
                            while s[end - 1] in " \t":
                                end -= 1
                            e = end
                            if e2 < n and s[e2] == "#":
                                plain_open = False
                                break
                            if e2 >= n or s[e2] not in "\r\n":
                                break
                    val = s[a:e]
                    if multi:
                        val = _FOLD.sub(_fold_repl, val)
                        ls = _last_line_start(s, a, e, ls)
                else:
                    plain_open = False
                if val is None:
                    val = s[a:e]
                app((SCALAR, pstart, a, e, anchor, tag, style, val))
                if anchor is not None:
                    anchors.add(anchor)
                if multi and style != ":":
                    ls = _last_line_start(s, a, e, ls)
                last_end = e
                need = False
                i = e
                continue
            # ---- no node expected: continue the open structure --------------------------
            if not nl:
                raise fail(j + 1 if (c == ":" and plain_open) else j, "unexpected text")
            while kinds and inds[-1] > col:
                kk = kinds.pop()
                inds.pop()
                if sts.pop() == 1 and kk == 1:
                    app((SCALAR, last_end, last_end, last_end, None, None, ":", ""))
                app((MAP_END if kk else SEQ_END, last_end))
            ws_next = j + 1 >= n or s[j + 1] in _WS
            if not kinds or inds[-1] != col:
                # A `:` that could still be plain text of the scalar above: what follows it
                # is what cannot belong.
                in_scalar = (
                    c == ":"
                    and plain_open
                    and ws_next
                    and col >= cmin
                    and s.find("#", last_end, j) < 0
                    and not (cmin and _tab_gap(s, last_end, j, cmin))
                )
                raise fail(j + 1 if in_scalar else j, "unexpected indentation")
            if kinds[-1] == 0:
                if c == "-" and ws_next:
                    if tab:
                        raise fail(j, "a tab cannot indent a block collection")
                    i = j + 1
                    need = True
                    pi = col
                    inline_ok = True
                    same_ok = False
                    continue
                if len(kinds) > 1 and kinds[-2] == 1 and inds[-2] == col:
                    app((SEQ_END, last_end))
                    kinds.pop()
                    inds.pop()
                    sts.pop()
                else:
                    raise fail(j, "unexpected text in a block sequence")
            # the top frame is a mapping at this column
            if tab:
                raise fail(j, "a tab cannot indent a block collection")
            if c == "-" and ws_next:
                raise fail(j + 1, "a sequence entry cannot follow a mapping entry")
            st = sts[-1]
            if c == "?" and ws_next:
                if st == 1:
                    app((SCALAR, last_end, last_end, last_end, None, None, ":", ""))
                sts[-1] = 1
                if marks is not None:
                    marks[len(ev)] = j + 1
                i = j + 1
                need = True
                pi = col
                inline_ok = True
                same_ok = True
                continue
            if c == ":" and ws_next:
                i = j + 1
                need = True
                pi = col
                if st == 1:
                    sts[-1] = 0
                    inline_ok = True
                    same_ok = True
                else:
                    app((SCALAR, j, j, j, None, None, ":", ""))
                    inline_ok = False
                    same_ok = True
                continue
            if st == 1:
                app((SCALAR, last_end, last_end, last_end, None, None, ":", ""))
                sts[-1] = 0
            need = True
            pi = col - 1
            inline_ok = True
            same_ok = False
            mk = True
        # ---- end of the document ------------------------------------------------------------
        end_pos = last_end
        if need:
            app((SCALAR, end_pos, end_pos, end_pos, None, None, ":", ""))
        while kinds:
            kk = kinds.pop()
            inds.pop()
            if sts.pop() == 1 and kk == 1:
                app((SCALAR, end_pos, end_pos, end_pos, None, None, ":", ""))
            app((MAP_END if kk else SEQ_END, end_pos))
        if ended and s[j] == ".":
            app((DOC_END, j, j + 3, True))
            i = j + 3
            m = skip(s, i)
            if m.end() < n and not m.lastindex:
                raise fail(m.end(), "unexpected text after a document end marker")
            continue
        app((DOC_END, end_pos, end_pos, False))
        if ended:
            i = j
            ls = j  # the next document starts with a marker at the start of a line
            continue
        break
    if truncated:
        raise eof()
    app((STREAM_END, n))


_BEFORE_TAG = re.compile(r"(?:&[^ \t\r\n,\[\]{}]*)?(?:[ \t\r\n]+|#[^\r\n]*)*").match


def tag_span(text: str, off: int) -> tuple[int, int]:
    """Where the tag of the node whose properties begin at ``off`` starts and ends."""
    at = _BEFORE_TAG(text, off).end()
    m = _TAG(text, at)
    return (at, m.end()) if m else (at, at)


def tag_handle(text: str, off: int) -> str | None:
    """The handle of that tag as a ``%TAG`` directive names it; None when the node has no
    shorthand tag with a suffix."""
    m = _TAG(text, _BEFORE_TAG(text, off).end())
    if m is None or not m.group(2):
        return None
    handle = m.group(1)
    return "!" if handle is None else f"!{handle}!" if handle else "!!"
