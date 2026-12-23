"""Writing values as YAML text for edits: scalars, block and flow collections.

This is the small writer an edit needs to put a new value into a document. It takes the layout
(indentation step, line break, quote style) from the surrounding text, writes strings the way
the document writes them when it can, and the nearest style that works when it cannot. Nothing
here recurses on the value's nesting: collections are written with an explicit stack.
"""

from __future__ import annotations

import base64
import math
import re
from collections.abc import Mapping
from typing import Any

from .._styles import StyledDict, StyledList, StyledStr
from .._types import Tagged, WideFloat
from ._resolve import KEYWORDS, NUMBER_START, WORD_START
from ._resolve import number as _number

_YAML = "tag:yaml.org,2002:"
# Printable ASCII that a tag cannot hold as it is. A "%" stays when it starts an escape that
# reading leaves in place (of "%" itself, or of a byte above ASCII).
_TAG_UNSAFE = re.compile(r'[ !"<>\\^`{|}\[\],]|%(?!25|[89A-Fa-f][0-9A-Fa-f])')

# What a plain scalar must not hold or start with.
_PLAIN_BAD = re.compile(
    r"[\x00-\x1f\x7f-\x9f\u2028\u2029\ufeff\ufffe\uffff]"  # controls, breaks, tab
    r"|: |:$| #|^[ ]|[ ]$"  # key, comment, edge blanks
    r"|^[,\[\]{}#&*!|>'\"%@`]"  # indicators that open another construct
    r"|^[-?:](?:[ ]|$)"  # block indicators
    r"|^(?:---|\.\.\.)"  # document markers
)
_FLOW_BAD = re.compile(r"[,\[\]{}:]")
# A date with a time: its colons stand before digits, which is plain in flow style too.
_TIME = re.compile(r"[0-9]{4}-[0-9]{1,2}-[0-9]{1,2}(?:[Tt]| +)[0-9][0-9:. Zz+-]*(?<![: ])\Z")
_SQ_BAD = re.compile(r"[\x00-\x08\x0a-\x1f\x7f-\x9f\u2028\u2029\ufeff\ufffe\uffff]")
_DQ_NEEDS = re.compile('[\\\\"\x00-\x1f\x7f-\x9f\u2028\u2029\ufeff\ufffe\uffff]')
_DQ_NAMES = {
    "\\": "\\\\", '"': '\\"', "\n": "\\n", "\t": "\\t", "\r": "\\r", "\0": "\\0",
    "\x07": "\\a", "\x08": "\\b", "\x0b": "\\v", "\x0c": "\\f", "\x1b": "\\e",
}  # fmt: skip
# Words that read as null, a boolean (either schema) or a 1.1 value; compared in lower case.
RESERVED = frozenset(("y", "n", "yes", "no", "true", "false", "on", "off", "null", "~"))
# Scalars that begin like a number (after signs, dots and underscores) and use only the
# characters numbers, timestamps and their variants use, or an infinity or nan.
_NUMBERISH = re.compile(
    r"[-+._]*[0-9][-+_.:,0-9a-fA-FxXoOTtZz ]*\Z|[-+]*\.(?:[iI][nN][fF]|[nN][aA][nN])"
).match
_BLOCK_BAD = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u2028\u2029\ufeff\ufffe\uffff]")


def _dq_escape(m: re.Match[str]) -> str:
    c = m.group()
    r = _DQ_NAMES.get(c)
    if r is not None:
        return r
    o = ord(c)
    return f"\\x{o:02x}" if o < 0x100 else f"\\u{o:04x}"


def double_quoted(s: str) -> str:
    return '"' + _DQ_NEEDS.sub(_dq_escape, s) + '"'


def single_quoted(s: str) -> str:
    return "'" + s.replace("'", "''") + "'"


def single_ok(s: str) -> bool:
    return _SQ_BAD.search(s) is None


def resolves_to_str(s: str) -> bool:
    """True when the plain scalar ``s`` reads as a string under the Core schema."""
    c = s[:1]
    if c in NUMBER_START:
        try:
            return type(_number(s, None, {})) is str
        except Exception:  # noqa: BLE001 - a number too long to read is a number
            return False
    if c in WORD_START or not c:
        return s not in KEYWORDS
    return True


def misread(s: str) -> bool:
    """Whether some reader takes the plain scalar ``s`` for something other than this string: a
    YAML 1.1 reader, or a common one that accepts more forms than either schema. A string that
    is written new, by a dump or by an edit, is quoted then."""
    return s in ("<<", "=") or s.lower() in RESERVED or _NUMBERISH(s) is not None


_FLOW_INDICATOR = re.compile(r"[][{},]").search
_MARKER = re.compile(r"(?:---|\.\.\.)(?:[ \t]|$)").match


def plain_misread(s: str) -> bool:
    """Whether ``s``, standing plain in a document, is a string that is ``misread``. An edit that
    puts text in its place may leave that plain too: the author already writes such text so."""
    return misread(s) and resolves_to_str(s)


def _plain_stands(token: str, flow: bool) -> bool:
    """Whether a plain scalar taken from a document reads the same where it goes: flow style
    gives its indicators a meaning, and at the root a marker ends the document."""
    return not (flow and _FLOW_INDICATOR(token)) and not _MARKER(token)


class Source:
    """A scalar that a copy or move takes along, with the text it is written as. It equals only
    itself: two spellings of one string stay two, as keys too."""

    __slots__ = ("block", "spelled", "style", "tag", "text", "token", "value")

    def __init__(
        self,
        value: Any,
        text: str,
        style: str,
        tag: str | None,
        spelled: str,
        token: str | None,
        block: MovedBlock | None,
    ) -> None:
        self.value = value
        self.text = text  # the string the scalar holds, before its tag or the schema reads it
        self.style = style
        self.tag = tag
        self.spelled = spelled  # the tag as the document writes it
        self.token = token  # None: more than one line
        self.block = block  # a block scalar with its lines

    def written(self, flow: bool, key: bool) -> tuple[str, str, str]:
        """``(text without the tag, style, value text)`` on one line: as the source has it
        where that works here."""
        token = self.token
        if token == "":
            if self.tag is None:
                return "null", ":", "null"
            if not key:  # a key needs text: "!t:" would be one tag
                return "", ":", ""
        elif token is not None and (self.style != ":" or _plain_stands(token, flow)):
            return token, self.style, self.text
        hint = self.style if self.style in "'\"" else None
        # A plain scalar may stay plain; a block scalar that cannot stay one is a string like
        # any other.
        plain = self.style == ":"
        return scalar_inline(self.text, hint, flow, key, plain and self.tag is not None, plain)


def plain_ok(s: str, flow: bool = False, key: bool = False, tagged: bool = False) -> bool:
    """Whether the string ``s`` can be written plain and read back as exactly ``s``."""
    if not s or _PLAIN_BAD.search(s):
        return False
    if flow and _FLOW_BAD.search(s):
        return False
    if key and len(s) > 1024:
        return False
    return tagged or resolves_to_str(s)


def tag_text(tag: str) -> str:
    """A tag as it is written in a document: characters that cannot stand in it are escaped
    again, because reading had expanded the escapes."""
    if tag.startswith(_YAML):
        return "!!" + _escape_tag(tag[len(_YAML) :], "")
    if tag.startswith("!"):
        return "!" + _escape_tag(tag[1:], "")
    # A comma ends a shorthand tag in flow style, but is kept in the verbatim form.
    return "!<" + _escape_tag(tag, "!,[]") + ">"


def _escape_tag(body: str, more: str) -> str:
    def escape(m: re.Match) -> str:
        c = m.group()
        return c if c in more else f"%{ord(c):02X}"

    return _TAG_UNSAFE.sub(escape, body)


def float_text(v: float) -> str:
    if type(v) is WideFloat:
        return v.exact
    if v != v:
        return ".nan"
    if math.isinf(v):
        return ".inf" if v > 0 else "-.inf"
    return repr(v)


def scalar_inline(
    v: Any,
    hint: Any = None,
    flow: bool = False,
    key: bool = False,
    tagged: bool = False,
    kept: bool = False,
) -> tuple[str, str, str]:
    """``(text, style, value text)`` of a scalar written on one line.

    ``hint`` is the style the surroundings use for strings (``:`` ``'`` ``"``), or a pair of them:
    for a string that must be quoted, and for one that could be plain. A string that is
    ``misread`` is quoted unless a tag says what it is, the caller asked for it plain, or it is
    ``kept`` plain: it takes the place of such a string."""
    if v is None:
        return "null", ":", "null"
    t = type(v)
    if t is Source:
        text, style, value = v.written(flow, key)
        if v.spelled:
            text = v.spelled + " " + text if text else v.spelled
        return text, style, value
    if t is bool:
        s = "true" if v else "false"
        return s, ":", s
    if t is int:
        s = str(v)
        return s, ":", s
    if t is float:
        s = float_text(v)
        return s, ":", s
    if isinstance(v, bool):
        s = "true" if v else "false"
        return s, ":", s
    if isinstance(v, int):
        s = str(int(v))
        return s, ":", s
    if isinstance(v, float):
        s = float_text(v if t is WideFloat else float(v))
        return s, ":", s
    if isinstance(v, (bytes, bytearray, memoryview)):
        s = base64.b64encode(bytes(v)).decode("ascii")
        return "!!binary " + s, ":", s
    if isinstance(v, str):
        # Exactly a str: what is read back must not be the caller's or our own subclass.
        s = str.__add__(v, "")
        # Asked for by the caller: plain wherever it reads back, as dumps writes it.
        asked_plain = False
        if type(v) is StyledStr:
            asked_plain = v.hint == ":"
            # A block style cannot be written on one line: double quotes hold anything.
            hint = '"' if v.hint in '"|>' else ("'" if v.hint == "'" else None)
        if hint == '"':
            return double_quoted(s), '"', s
        if hint == "'":
            if single_ok(s):
                return single_quoted(s), "'", s
            return double_quoted(s), '"', s
        strict = flow and not (asked_plain and _TIME.match(s))
        plain = plain_ok(s, strict, key, tagged) and (
            tagged or kept or asked_plain or not misread(s)
        )
        if type(hint) is tuple:  # from the siblings: which one counts depends on the string
            hint = hint[plain]
            if hint is not None:
                return scalar_inline(s, hint, flow, key, tagged)
        if plain:
            return s, ":", s
        if single_ok(s):
            return single_quoted(s), "'", s
        return double_quoted(s), '"', s
    raise TypeError(f"cannot write a {type(v).__name__} as YAML")


class Unbuilt(str):
    """The header of a block scalar whose text is over the room there is: its lines were not
    put together. A caller that would have written it refuses the edit."""


def block_scalar(
    s: str,
    style: str,
    ci: int,
    nl: str,
    chomp: str | None,
    par: int,
    indicator: bool,
    largest: int | None = None,
) -> tuple[str, int] | None:
    """A literal (``|``) or folded (``>``) scalar: its header and content lines, without the
    break that ends the last line. Returns ``(text, trailing newline count)`` or None when the
    style cannot hold the string.

    ``ci`` is the content indentation, ``par`` the indentation of the parent collection,
    ``chomp`` the old header's chomping indicator (a ``+`` stays while the value allows it) and
    ``indicator`` whether the old header carried an indentation indicator. Text of more than
    ``largest`` characters is not built (indentation times lines can be far more than the
    string): what comes back is then ``Unbuilt``."""
    if _BLOCK_BAD.search(s) or "\r" in s:
        return None
    body = s.rstrip("\n")
    t = len(s) - len(body)
    if not body:
        if s:
            return None
        head = style + "-"
        return head, 0
    if t == 0:
        ch = "-"
    elif t == 1:
        ch = "+" if chomp == "+" else ""
    else:
        ch = "+"
    lines = body.split("\n")
    first = next(line for line in lines if line)
    need = first[0] in " \t"
    head = style
    if need or indicator:
        n = ci - par
        if not 1 <= n <= 9:
            return None
        head += str(n)
    head += ch
    if style == ">":
        if any(line[:1] == "\t" for line in lines):
            return None
        # The non-empty lines, and the line breaks to write between each and the next.
        parts = re.split(r"(\n+)", body)
        text, breaks = parts[0::2], []
        for before, run, after_it in zip(text, parts[1::2], text[1:], strict=False):
            # Folding turns one break between two lines of text into a space, so one more is
            # written there. A line that starts with a space keeps the breaks around it, and
            # empty lines before the first one need the break that ends the header.
            kept = before and (before[0] == " " or after_it[0] == " ")
            breaks.append(len(run) + (0 if kept else 1))
    if largest is not None:
        # The exact length of what would be built below.
        if style == "|":
            filled = len(lines) - lines.count("")
            size = len(lines) * len(nl) + sum(map(len, lines)) + filled * ci
        else:
            filled = len(text) - text.count("")
            size = sum(map(len, text)) + filled * ci
            size += len(nl) * (sum(breaks) + bool(text[0]))
        if len(head) + size > largest:
            return Unbuilt(head), t
    pad = " " * ci
    out = [head]
    if style == "|":
        for line in lines:
            out.append(nl + (pad + line if line else ""))
    else:
        if text[0]:
            out.append(nl + pad + text[0])
        for count, line in zip(breaks, text[1:], strict=True):
            out.append(nl * count + pad + line)
    return "".join(out), t


def _is_map(v: Any) -> bool:
    return isinstance(v, Mapping)


def _is_seq(v: Any) -> bool:
    return isinstance(v, (list, tuple))


def is_collection(v: Any) -> bool:
    if isinstance(v, Tagged):
        v = v.value
    return isinstance(v, (list, tuple, Mapping))


def _is_tagged_scalar_wrapper(v: Any) -> bool:
    return isinstance(v, Tagged) and not is_collection(v)


class Layout:
    """How new block text is laid out."""

    __slots__ = ("hint", "key_hint", "nl", "seq_off", "step")

    def __init__(
        self,
        step: int = 2,
        seq_off: int | None = None,
        nl: str = "\n",
        hint: Any = None,
        key_hint: Any = None,
    ) -> None:
        self.step = step
        self.seq_off = step if seq_off is None else seq_off
        self.nl = nl
        self.hint = hint
        self.key_hint = key_hint


def _key_text(k: Any, lay: Layout, bounds: Any = None) -> tuple[str, bool]:
    """A mapping key as text, and whether it needs the explicit ``? `` form (it is too long to
    be an implicit key)."""
    if type(k) is Source:
        text = scalar_inline(k, None, False, True)[0]
        return text, len(text) > 1024
    if isinstance(k, Tagged) and isinstance(k.value, str):
        text = scalar_inline(k.value, lay.key_hint, False, True, True)[0]
        text = tag_text(k.tag) + " " + text  # the tag counts towards the length of the key
        return text, len(text) > 1024
    if isinstance(k, str) and len(k) > 1024:
        return scalar_inline(k, lay.key_hint, False, False)[0], True
    if isinstance(k, (str, int, float, bool, bytes)) or k is None:
        # An integer or binary data can be written longer than an implicit key may be.
        text = scalar_inline(k, lay.key_hint, False, True)[0]
        return text, len(text) > 1024
    if isinstance(k, Tagged) or _is_map(k) or isinstance(k, (list, tuple)):
        # A collection used as a key: the explicit form, the key itself in flow style.
        return flow_text(k, None, bounds), True
    raise TypeError(f"cannot write a {type(k).__name__} as a mapping key")


def flow_text(v: Any, hint: Any = None, bounds: Any = None, gone: str = "") -> str:
    """A value in flow style on one line."""
    room = None if bounds is None else bounds.room(gone)
    size = counted = 0
    out: list[str] = []
    # Work items: strings are output as they are; ("v", value) are still to be written; a
    # tuple ("close", text) ends a collection.
    work: list[Any] = [("v", v)]
    while work:
        if room is not None:
            while counted < len(out):
                size += len(out[counted])
                counted += 1
            if size > room:
                raise bounds.too_large()
        w = work.pop()
        if type(w) is str:
            out.append(w)
            continue
        val = w[1]
        tag = ""
        if isinstance(val, Tagged):
            tag = tag_text(val.tag) + " "
            val = val.value
        if _is_map(val):
            if not val:
                out.append(tag + "{}")
                continue
            out.append(tag + "{")
            items = list(val.items())
            seq: list[Any] = []
            for i, (k, x) in enumerate(items):
                seq.append(("k", k, i > 0))
                seq.append(("v", x))
            seq.append("}")
            work.extend(reversed(_flow_map_items(seq, hint)))
        elif _is_seq(val):
            if not val:
                out.append(tag + "[]")
                continue
            out.append(tag + "[")
            seq2: list[Any] = []
            for i, x in enumerate(val):
                if i:
                    seq2.append(", ")
                seq2.append(("v", x))
            seq2.append("]")
            work.extend(reversed(seq2))
        else:
            text = scalar_inline(val, hint, True)[0]
            out.append(tag + text if tag else text)
    return "".join(out)


def _flow_map_items(seq: list[Any], hint: Any) -> list[Any]:
    out: list[Any] = []
    for w in seq:
        if type(w) is tuple and w[0] == "k":
            if w[2]:
                out.append(", ")
            key = w[1]
            tag = ""
            if isinstance(key, Tagged):
                tag, key = tag_text(key.tag) + " ", key.value
            if is_collection(key):
                # A collection as a key takes the explicit form; written from the same stack.
                out += ["? ", ("v", w[1]), ": "]
            else:
                out.append(tag + scalar_inline(key, hint, True, True)[0] + ": ")
        else:
            out.append(w)
    return out


def block_styles(hint: str) -> tuple[str, ...]:
    """The block scalar styles to try for a hinted string, the wanted one first."""
    if hint == "|":
        return ("|",)
    return (">", "|") if hint == ">" else ()


class MovedBlock(str):
    """The string of a block scalar being moved, with its text as written: what follows the
    ``|`` or ``>`` on the header line, and the content lines without the old indentation."""

    __slots__ = ("indicator", "lines", "style")
    style: str
    indicator: str
    lines: list[str]

    def keeps(self) -> bool:
        return "+" in self.indicator.split("#")[0]

    def indent(self, ci: int, par: int) -> int:
        """The column of the content under a parent at column ``par``: ``ci`` unless the header
        says how deep it is."""
        digit = next((c for c in self.indicator.split("#")[0] if c in "123456789"), None)
        return par + int(digit) if digit else ci

    def written(self, ci: int, par: int, nl: str, largest: int | None = None) -> tuple[str, int]:
        """The scalar under a parent at column ``par``, and the line breaks its value ends
        with. Over ``largest`` characters it is not put together: ``Unbuilt``."""
        ci = self.indent(ci, par)
        breaks = len(self) - len(self.rstrip("\n"))
        head = self.style + self.indicator
        if largest is not None:
            size = len(head) + len(nl) * len(self.lines) + sum(map(len, self.lines))
            if size + ci * (len(self.lines) - self.lines.count("")) > largest:
                return Unbuilt(head), breaks
        pad = " " * ci
        body = "".join(nl + (pad + line if line else "") for line in self.lines)
        return head + body, breaks


def block_text(
    v: Any,
    indent: int,
    lay: Layout,
    inline_first: bool = False,
    following: int = 1,
    after: int | None = None,
    bounds: Any = None,
    gone: str = "",
) -> str:
    """A non-empty collection in block style; lines are joined with the layout's break and
    the last line has none. With ``inline_first`` the first line carries no indentation (it
    follows a ``- `` on the same line).

    ``following`` is how many line breaks the text after this one supplies at once: a keep
    scalar (``|+``) ending the text writes the rest of the blank lines it needs. ``after`` is the
    indentation of a comment line that follows: a block scalar that ends the text and is not
    indented deeper than it would swallow the comment.

    ``bounds`` are the limits of the document being edited and ``gone`` the text this takes the
    place of: rendering stops as soon as it is past what the size limit leaves room for."""
    room = None if bounds is None else bounds.room(gone)
    nl = lay.nl
    step = lay.step
    out: list[str] = []
    # A frame is [entries, next index, indent, is_map]
    stack: list[list[Any]] = []
    cur: str | None = None  # the text the next entry's line starts with, instead of indentation
    top = v
    if isinstance(top, Tagged):
        top = top.value
    stack.append([_entries(top), 0, indent, _is_map(top)])
    # Quoting is copied from the siblings of what is added, so only the entries of the first
    # frame follow the layout's hints; content nested inside a new member is written plain.
    bare = Layout(step, lay.seq_off, nl)
    if inline_first:
        cur = ""
    size = counted = 0
    while stack:
        if room is not None and counted < len(out):
            size += sum(map(len, out[counted:])) + len(nl) * (len(out) - counted)
            counted = len(out)
            if size - len(nl) > room:
                raise bounds.too_large()
        fr = stack[-1]
        ents, i, ind, is_map = fr
        if i >= len(ents):
            stack.pop()
            continue
        fr[1] = i + 1
        ent = ents[i]
        lead = cur if cur is not None else " " * ind
        cur = None
        if is_map:
            k, x = ent
            ktxt, explicit = _key_text(k, lay if len(stack) == 1 else bare, bounds)
            if explicit:
                out.append(lead + "? " + ktxt)
                line = " " * ind + ":"
            else:
                line = lead + ktxt + ":"
        else:
            x = ent
            line = lead + "-"
        tag = ""
        if isinstance(x, Tagged):
            tag = tag_text(x.tag)
            x = x.value
        if (type(x) is StyledDict or type(x) is StyledList) and x.hint == "f" and x:
            out.append(line + " " + (tag + " " if tag else "") + flow_text(x, None, bounds, gone))
            continue
        if _is_map(x) and x:
            if is_map or tag:
                out.append(line + (" " + tag if tag else ""))
            else:
                cur = line + " "
            stack.append([_entries(x), 0, ind + (step if is_map else 2), True])
            continue
        if _is_seq(x) and x:
            if is_map or tag:
                out.append(line + (" " + tag if tag else ""))
            else:
                cur = line + " "
            stack.append([_entries(x), 0, ind + (lay.seq_off if is_map else 2), False])
            continue
        if _is_map(x) or _is_seq(x):
            out.append(line + " " + (tag + " " if tag else "") + ("{}" if _is_map(x) else "[]"))
            continue
        styles: tuple[str, ...] = ()
        if type(x) is Source and x.block is not None:
            tag, x = x.spelled, x.block
        elif type(x) is Source and x.style in "|>" and x.tag is None:
            x = x.text  # no lines to take along: written as any other string
        if type(x) is MovedBlock:
            # The bytes are kept, unless a line that follows would become part of the value.
            ci = ind + (step if is_map else 2)
            last = all(f[1] >= len(f[0]) for f in stack)
            text, t = x.written(ci, ind, nl, room)
            extra = 0
            if x.keeps():
                extra = t - following if last else t - 1
            if last and after is not None and after >= ci:
                extra = -1
            if extra >= 0:
                if type(text) is Unbuilt:
                    raise bounds.too_large()
                out.append(line + " " + (tag + " " if tag else "") + text + nl * extra)
                continue
            x = str.__str__(x)
        elif type(x) is StyledStr:
            styles = block_styles(x.hint)
        elif isinstance(x, str) and "\n" in x and not tag:
            styles = ("|",)
        if styles:
            ci = ind + (step if is_map else 2)
            last = all(f[1] >= len(f[0]) for f in stack)
            written = None
            for style in styles:
                blk = block_scalar(x, style, ci, nl, None, ind, False, room)
                if blk is None or (after is not None and after >= ci and last):
                    continue
                text, t = blk
                extra = t - 1 if t > 1 else 0
                if t > 1 and last:
                    extra = t - following  # this scalar ends the text
                if extra >= 0:
                    if type(text) is Unbuilt:
                        raise bounds.too_large()
                    written = (tag + " " if tag else "") + text + nl * extra
                    break
            if written is not None:
                out.append(line + " " + written)
                continue
        text, _style, _val = scalar_inline(x, lay.hint if len(stack) == 1 else None)
        out.append(line + " " + (tag + " " if tag else "") + text)
    if room is not None:
        size += sum(map(len, out[counted:])) + len(nl) * (len(out) - counted)
        if size - len(nl) > room:
            raise bounds.too_large()
    return nl.join(out)


def _entries(v: Any) -> list:
    if _is_map(v):
        return list(v.items())
    return list(v)
