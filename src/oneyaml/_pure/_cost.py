"""What a node costs the alias byte budget: the one place that works it out.

The cost is the most text a call can hand out for the node: its value, its anchor name, and its
tag written out or as it is written, whichever is longer. A collection costs the sum of what is
in it."""

from __future__ import annotations

from typing import Any

from .._types import Tagged, WideFloat
from ._parser import tag_span
from ._resolve import _NUMBER, INF, KEYWORDS, NINF, NUMBER_START, WORD_START, _note_range

_YAML = "tag:yaml.org,2002:"
INT_TAG = _YAML + "int"
FLOAT_TAG = _YAML + "float"
_NO_TEXT = frozenset(_YAML + t for t in ("bool", "null"))
_BINARY = _YAML + "binary"


def text_bytes(v: str) -> int:
    return len(v) if v.isascii() else len(v.encode("utf-8", "surrogatepass"))


def value_bytes(x: Any) -> int:
    """The bytes of text a scalar value stands for (what a copy of it would hold)."""
    t = type(x)
    if t is str:
        return len(x) if x.isascii() else len(x.encode("utf-8", "surrogatepass"))
    if t is bytes:
        return len(x)
    if t is WideFloat:
        return len(x.exact)
    if t is int:
        # Past 64 bits the loader keeps the text; estimate its length in decimal digits.
        return 0 if -(1 << 63) <= x < (1 << 63) else x.bit_length() * 30103 // 100000 + 1
    if t is Tagged:
        return value_bytes(x.value)
    if isinstance(x, str):  # one that says how it is to be written
        return value_bytes(str.__str__(x))
    return 0


def number_cost(text: str) -> int:
    """What a number costs, by its text: nothing for one that fits a machine word or a float,
    the text of a longer integer or of a number no float can hold, and the digits of an octal or
    hexadecimal one. Text that only looks like a number costs what it holds."""
    if len(text) <= 18 and text.isdigit():
        return 0
    m = _NUMBER(text)
    if m is None:
        return text_bytes(text)
    g = m.lastindex
    if g == 1:
        return len(text) if len(text) - (text[0] in "+-") > 18 else 0
    if g == 2 or g == 3:
        return len(text) - 2
    if g == 4 and _past_a_float(m[4]):
        return len(text)
    return 0


def _past_a_float(text: str) -> bool:
    """Whether a float cannot hold the number ``text``: it is then handed on with its text."""
    # Only an exponent or hundreds of digits can take a number out of range.
    if len(text) < 300 and "e" not in text and "E" not in text:
        return False
    wide: dict[int, float] = {}
    x = float(text)
    if x == 0.0 or x in (INF, NINF):
        _note_range(x, text, wide)
    return bool(wide)


def scalar_cost(text: str, tag: str | None, style: str) -> int:
    """The bytes the value of a scalar costs, from the text it holds."""
    if tag is None:
        if style == ":":
            c = text[:1]
            if c in NUMBER_START:
                return number_cost(text)
            if c in WORD_START and text in KEYWORDS:
                return 0
    elif tag == INT_TAG:
        return number_cost(text)
    elif tag == FLOAT_TAG:
        return len(text) if _past_a_float(text) else 0
    elif tag in _NO_TEXT:
        return 0
    elif tag == _BINARY:
        data = "".join(text.split())
        return max(len(data) * 3 // 4 - data.count("="), 0)
    return text_bytes(text)


def node_cost(
    value: Any, tag: str | None = None, text: str = "", at: int = 0, anchor: str | None = None
) -> int:
    """The bytes a node costs, apart from the nodes below it. ``value`` is ``None`` for a
    collection. ``text`` and ``at``, where there are any, say where the node was written."""
    cost = value_bytes(value)
    if anchor is not None:
        cost += text_bytes(anchor)
    if tag is None or tag == "!":  # "!" alone is no tag that could be handed out
        return cost
    written = text_bytes(tag)
    if text:
        start, end = tag_span(text, at)
        # A verbatim tag has no handle: there is nothing but its written-out form.
        if end - start > written and not text.startswith("!<", start):
            written = max(written, text_bytes(text[start:end]))
    return cost + written
