"""Build Python values from parser events.

One pass over the event list with explicit stacks: no recursion follows the nesting of the
input, whatever its depth.

Aliases share: an alias to a collection yields the very object the anchor made, so a document
that expands exponentially when written out loads in time proportional to its size. What the
sharing hides is charged instead: each alias adds the nodes and bytes a copy would hold to a
running total, and the load is refused when the total passes the alias budgets.

A self-referential alias (``&a [*a]``) cannot be built: an anchor only names a node once the
node is complete, and an alias met earlier is refused as soon as it is read.
"""

from __future__ import annotations

import sys
from functools import partial as partial_map
from itertools import islice
from typing import Any

from .._errors import YAMLError, make_error
from .._hashes import FREE, MESSAGE, colliding_key, tagged_collides
from .._limits import _NONE, shared_budget_message
from .._types import FrozenMapping, Tagged, freeze
from ._cost import (
    FLOAT_TAG,
    INT_TAG,
    node_cost,
    number_cost,
    scalar_cost,
    text_bytes,
    value_bytes,
)
from ._decode import decode
from ._parser import (
    ALIAS,
    DOC_END,
    DOC_START,
    MAP_END,
    MAP_START,
    SCALAR,
    SEQ_END,
    SEQ_START,
    TAG_LIMIT_MESSAGE,
    Extent,
    TagBudget,
    empty_key_offset,
    linecol,
    parse_events,
    tag_span,
)
from ._resolve import (
    _NUMBER,
    COLLECTION_OK,
    KEYWORDS,
    NUMBER_START,
    WORD_START,
    Fail,
    long_tag,
    number,
    tagged_scalar,
    written_nonzero,
)
from ._resolve import _WRONG_FOR_COLLECTION as _WRONG_COLLECTION
from ._resolve11 import (
    KEYWORDS11,
    MERGE,
    NUMBER_START11,
    WORD_START11,
    number11,
    tag_collection11,
    tag_collection_text,
    tagged_scalar11,
    tagged_scalar_text,
)

_OPEN = object()  # an anchor whose node is not finished yet
_MISSING = object()
# How deep collections may nest inside one mapping key. Keys are hashed and compared by the
# interpreter, which recurses in C once per level; real keys are a few levels at most. Fixed:
# it does not follow ``Limits``, and the native backend uses the same number.
KEY_DEPTH = 200
_COLLECTIONS = (list, tuple, dict, FrozenMapping, Tagged, set, frozenset)
_UNFROZEN = (list, dict, Tagged)


class Parsed:
    """A parsed stream: its text, its events and what building values from them needs.

    Parsing and building are separate steps so that a caller whose build fails can compose the
    same events another way without reading the text again."""

    __slots__ = ("args", "events", "text")

    def __init__(self, text: str, events: list[tuple], args: tuple) -> None:
        self.text = text
        self.events = events
        self.args = args


def parse(data: Any, limits: Any, schema: str = "core", multi: bool = True) -> Parsed:
    """Read ``data`` into events, checking the limits that need only the events. ``schema`` and
    ``multi`` are as for ``load``: a duplicate key or an alias bomb that comes before a syntax
    error is reported first, which takes a build of the events read so far."""
    if schema not in _SCHEMAS:
        raise ValueError(f"unknown schema {schema!r}")
    depth, nf, nfloor, bf, bfloor, input_size, scalar_size, documents, digits = limits._native
    binary = isinstance(data, (bytes, bytearray, memoryview))
    if input_size < _NONE and binary and len(data) > input_size:
        raise make_error(f"the input is over the limit of {input_size} bytes", "limit")
    text = decode(data)
    if input_size < _NONE and not binary and _utf8_len(text) > input_size:
        raise make_error(f"the input is over the limit of {input_size} bytes", "limit")
    tags = TagBudget(bf, bfloor)
    args = (
        None if digits >= _NONE else digits,
        None if depth >= _NONE else depth,
        (nf, nfloor, bf, bfloor),
        limits.key_collisions,
        tags.costs,
        limits.alias_per_stream,
    )
    events: list[tuple] = []
    try:
        try:
            events = parse_events(text, sys.maxsize if depth >= _NONE else depth, tags)
        except YAMLError as exc:
            # The event list the parser kept is not part of the error. It is read once more
            # because a reader that builds as it goes meets a duplicate key or an alias bomb
            # that comes before the syntax error first.
            raw = exc.__dict__.pop("raw_events", None)
            if raw:
                events = raw
                _check_key_depth(text, raw, multi, args, schema)
                _build(text, raw, multi, *args, partial=True, schema=schema)
            raise
        if scalar_size < _NONE or documents < _NONE:
            _check_sizes(events, scalar_size, documents)
    except Fail as exc:
        raise _fail_error(text, exc, events) from None
    return Parsed(text, events, args)


def build(parsed: Parsed, multi: bool, schema: str = "core", hooks: tuple | None = None) -> Any:
    """The value of the single document of ``parsed`` (``multi=False``) or a list of every
    document (``multi=True``). ``hooks`` is ``(parse_float, tags)`` or None (see ``load_with``)."""
    try:
        docs = _build(parsed.text, parsed.events, multi, *parsed.args, schema=schema, hooks=hooks)
    except Fail as exc:
        fault = exc
        try:
            _check_key_depth(parsed.text, parsed.events, multi, parsed.args, schema)
        except Fail as first:
            fault = first
        raise _fail_error(parsed.text, fault, parsed.events) from None
    if multi:
        return docs
    return docs[0] if docs else None


def deep_key(events: Any) -> tuple[int, int] | None:
    """Where a load that builds as it reads refuses a key as nested too deeply: the index of the
    event at which it does, and the offset where the outermost key starts. None if it never does.

    A build here meets a key only once it is complete, so this walk is how a refused input gets
    the same answer from both backends. It runs only after a failure."""
    # An open collection: [its own nodes are keys, is a mapping, children, tallest child,
    # anchor, is inside a key]
    stack: list[list] = []
    heights: dict[str, Any] = {}
    depth = start = 0
    for i, e in enumerate(events):
        k = e[0]
        if k == DOC_START:
            heights = {}
            continue
        if k == DOC_END:
            continue
        top = stack[-1] if stack else None
        in_key = top is not None and (top[0] or (top[1] and not top[2] & 1))
        if k in (MAP_START, SEQ_START):
            if in_key:
                if not depth:
                    start = e[2]
                if depth >= KEY_DEPTH:
                    return i, start
                depth += 1
            anchor = e[3]
            # An anchored key is built as written and frozen when it is complete.
            frame = [in_key and anchor is None, k == MAP_START, 0, 0, anchor, in_key]
            if anchor is not None:
                heights[anchor] = frame
            stack.append(frame)
            continue
        if k == SCALAR:
            height = 0
            if e[4] is not None:
                heights[e[4]] = 0
        elif k == ALIAS:
            height = heights.get(e[3], 0)
            if type(height) is not int:
                height = 0  # inside the node it names: the build refuses that
            if in_key and depth + height > KEY_DEPTH:
                return i, start if depth else e[1]
        elif k in (MAP_END, SEQ_END):
            frame = stack.pop()
            _, _, _, tallest, anchor, was_key = frame
            height = tallest + 1
            if was_key:
                depth -= 1
            if anchor is not None:
                if heights.get(anchor) is frame:
                    heights[anchor] = height
                if was_key and depth + height > KEY_DEPTH:
                    return i, start
        else:
            continue
        if stack:
            parent = stack[-1]
            parent[2] += 1
            if height > parent[3]:
                parent[3] = height
    return None


def _check_key_depth(text: str, events: list[tuple], multi: bool, args: tuple, schema: str) -> None:
    """Raise what a load meets first in ``events`` if they hold a key that is nested too deeply."""
    found = deep_key(events)
    if found is None:
        return
    i, offset = found
    # An alias is charged to the budgets before its depth is looked at.
    before = events[: i + (events[i][0] == ALIAS)]
    _build(text, before, multi, *args, partial=True, schema=schema)
    raise Fail(f"a mapping key nests deeper than {KEY_DEPTH} levels", "limit", offset)


def _fail_error(text: str, exc: Fail, events: list[tuple]) -> YAMLError:
    off = exc.offset
    if type(off) is _EmptyKey:
        off = empty_key_offset(text, events, off.event)
    line, col = linecol(text, 0 if off is None else off)
    return make_error(exc.message, exc.category, line, col, off)


def load(data: Any, limits: Any, multi: bool, schema: str = "core") -> Any:
    """The value of the single document in ``data`` (``multi=False``) or a list of every
    document (``multi=True``). ``limits`` is a ``Limits``. ``schema`` is ``"core"`` (YAML 1.2),
    ``"yaml11"`` (the rules of PyYAML's safe loader) or ``"text"`` (every scalar a string,
    tags ignored)."""
    return build(parse(data, limits, schema, multi), multi, schema)


def _hooked(number, tagged_scalar, tag_collection, parse_float, tags, ours):
    """The scalar and tag readers with the caller's hooks around them. Wrapping the readers keeps
    a load without hooks exactly as fast as it was: the build loop does not know about them."""
    if parse_float is not None:
        plain_number = number

        def number(v, cap, wide):  # noqa: F811
            r = plain_number(v, cap, wide)
            # The text of a finite float goes to the hook, as ``json`` does; ``.inf`` and
            # ``.nan`` are not numbers a decimal type can usually hold.
            if type(r) is float and v.lstrip("+-").lower() not in (".inf", ".nan"):
                return parse_float(v)
            return r

    if parse_float is not None or tags:
        plain_scalar = tagged_scalar
        plain_collection = tag_collection

        def tagged_scalar(tag, v, cap, wide):  # noqa: F811
            r = plain_scalar(tag, v, cap, wide)
            if type(r) is Tagged:
                return _make(tags, r, ours)
            return r

        def tag_collection(tag, v, is_map, e0):  # noqa: F811
            r = plain_collection(tag, v, is_map, e0)
            if type(r) is Tagged:
                return _make(tags, r, ours)
            return r

    return number, tagged_scalar, tag_collection


def _make(tags: Any, r: Tagged, ours: dict[int, Any]) -> Any:
    """``r``, or what the caller's hook for its tag makes of it. ``ours`` holds the tagged
    values whose tags the reader has already counted: its own, and one a hook hands back under
    the tag of the node."""
    make = tags.get(r.tag) if tags else None
    if make is None:
        ours[id(r)] = r
        return r
    made = make(r.value)
    if type(made) is Tagged and made.tag == r.tag:
        ours[id(made)] = made
    return made


def _number_extra(text: str, tag: str | None, style: str, v: Any, hooked: bool) -> int:
    """What a number costs beyond what its value says: the budget goes by the text, and with
    ``parse_float`` (``hooked``) a float is handed to the hook as text."""
    if tag is None:
        if style != ":" or text[:1] not in NUMBER_START:
            return 0
    elif tag == FLOAT_TAG:
        return scalar_cost(text, tag, style) - value_bytes(v)
    elif tag != INT_TAG:
        return 0
    if hooked and tag is None and type(v) in _PLAIN:
        m = _NUMBER(text)
        if m is not None and m.lastindex == 4:
            return len(text) - value_bytes(v)
    return number_cost(text) - value_bytes(v) if type(v) is int or type(v) is float else 0


def load_with(
    data: Any,
    limits: Any,
    multi: bool,
    *,
    merge_keys: bool = False,
    parse_float: Any = None,
    tags: Any = None,
    native_events: Any = None,
) -> Any:
    """``load`` with the options of the public readers: ``merge_keys`` applies ``<<`` entries,
    ``parse_float`` builds floats from their text, ``tags`` maps a tag to a function that builds
    a value from a ``Tagged`` node's plain content.

    The native backend passes its own event reader as ``native_events``; the values are then
    built here from its events, so both backends read the options the same way."""
    schema = "core-merge" if merge_keys else "core"
    hooks = (parse_float, tags) if parse_float is not None or tags else None
    if native_events is None:
        return build(parse(data, limits, schema, multi), multi, schema, hooks)
    depth, nf, nfloor, bf, bfloor, _size, _scalar, _docs, digits = limits._native
    args = (
        None if digits >= _NONE else digits,
        None if depth >= _NONE else depth,
        (nf, nfloor, bf, bfloor),
        limits.key_collisions,
        {},
        limits.alias_per_stream,
    )
    # The native reader checks the input and scalar sizes and the document count itself.
    try:
        events = native_events(data, limits, args[4])
        return build(Parsed(decode(data), events, args), multi, schema, hooks)
    except YAMLError:
        # The pure parser stops at faults the native events pass over (an alias with no anchor)
        # and reports what comes first in reading order. Its parse alone, which calls none of
        # the caller's functions, has the verdict the pure backend would give; with no fault
        # there, the one met above stands.
        parse(data, limits, schema, multi)
        raise


def _check_sizes(events: list[tuple], scalar_size: int, documents: int) -> None:
    """The limits that need only a look at the events (most callers set neither)."""
    if scalar_size < _NONE:
        for e in events:
            if long_tag(e, scalar_size):
                raise Fail(f"a tag is over the limit of {scalar_size} bytes", "limit", e[1])
            if e[0] == SCALAR:
                v = e[7]
                if len(v) > scalar_size or (
                    len(v) * 4 > scalar_size and _utf8_len(v) > scalar_size
                ):
                    raise Fail(f"a scalar is over the limit of {scalar_size} bytes", "limit", e[1])
    if documents < _NONE:
        count = 0
        for e in events:
            if e[0] == DOC_START:
                count += 1
                if count > documents:
                    raise Fail(f"the stream has more than {documents} documents", "limit", e[1])


def _byte_budget(text: str, start: int, end: int, factor: int, floor: int) -> int:
    """The alias byte budget once the document has been read up to ``end``, in UTF-8 bytes."""
    return max(factor * _utf8_len(text[start:end]), floor)


def _utf8_len(v: str) -> int:
    return len(v) if v.isascii() else len(v.encode("utf-8", "surrogatepass"))


def _build(  # noqa: C901
    text: str,
    events: list[tuple],
    multi: bool,
    cap: int | None,
    depth: int | None,
    budget: tuple[int, int, int, int],
    collisions: int | None = None,
    costs: dict[int, tuple[int, str]] | None = None,
    shared: bool = False,
    partial: bool = False,
    schema: str = "core",
    hooks: tuple | None = None,
) -> list[Any]:
    nf, nfloor, bf, bfloor = budget
    wide: dict[int, float] = WideKeys()
    keys_seen: dict[str, str] = {}
    intern_key = keys_seen.setdefault
    anchors: dict[str, Any] = {}
    # Collections that have been measured: id -> (nodes, bytes, height, the object itself). The
    # object is kept so its id cannot be reused while the entry exists.
    info: dict[int, tuple[int, int, int, Any]] = {}
    docs: list[Any] = []
    stack: list[tuple[list, tuple]] = []
    push = stack.append
    pop = stack.pop
    cur: list[Any] = []
    add = cur.append
    keywords, number_start, word_start, number, tagged_scalar, tag_collection, make_map = _SCHEMAS[
        schema
    ]
    parse_float = None
    if hooks is not None:
        ours: dict[int, Any] = {}
        info[_OURS] = (0, 0, 0, ours)
        parse_float = hooks[0]
        number, tagged_scalar, tag_collection = _hooked(
            number, tagged_scalar, tag_collection, *hooks, ours
        )
    merge_map = _map_merging
    if collisions is not None:
        make_map = partial_map(make_map, cap=collisions)
        merge_map = partial_map(_map_merging, cap=collisions)
    merge_seen = False
    missing = _MISSING
    # Where the document began (event index and offset), the collections closed since, and what
    # aliases have been charged so far.
    doc_i = doc_start = closed = 0
    charged_nodes = charged_bytes = 0
    extent = Extent(text, 0)
    # With ``shared`` the budgets hold for the stream too, since its documents are handed over
    # together: the nodes of earlier documents, and what aliases and tags have been charged.
    past_nodes = all_nodes = all_bytes = 0
    stream = Extent(text, 0)
    # What tags were charged for %TAG prefixes so far, what each anchored node holds of that,
    # and where the count stood when each anchored collection opened. Used only with ``costs``.
    tagged = tag_cost = 0
    held: dict[str, int] = {}
    marks: dict[int, int] = {}
    e: tuple = ()
    try:
        for i, e in enumerate(events):
            k = e[0]
            if k == SCALAR:
                v = e[7]
                tag = e[5]
                if tag is None:
                    if e[6] == ":":
                        c = v[:1]
                        if c in number_start:
                            v = number(v, cap, wide)
                        elif c in word_start or not c:
                            v = keywords.get(v, v)
                            if v is MERGE:
                                # Only a key of a mapping merges; anywhere else it is text.
                                if stack and stack[-1][1][0] == MAP_START and not len(cur) & 1:
                                    merge_seen = True
                                else:
                                    v = "<<"
                else:
                    tag_cost = node_cost(None, tag, text, e[1])
                    tagged += tag_cost
                    if costs and (cost := costs.get(id(tag))):
                        charged_bytes += cost[0]
                        all_bytes += cost[0]
                        if all_bytes > bfloor:
                            _check_tag(text, extent, charged_bytes, e[1], bf, bfloor)
                            _check_tag(text, stream, all_bytes, e[1], bf, bfloor, _SHARED)
                    v = tagged_scalar(tag, v, cap, wide)
                    if v is MERGE:  # the tag !!merge
                        if stack and stack[-1][1][0] == MAP_START and not len(cur) & 1:
                            merge_seen = True
                        else:
                            raise Fail(
                                "the merge tag is only meaningful on a mapping key", "construct"
                            )
                # A hook's object may not say how much text it holds.
                if hooks is not None and type(v) not in _PLAIN and (anchors or e[4] is not None):
                    _record_made(info, v, 1, value_bytes(e[7]), 0)
                # Inside an anchored collection a number's text is part of what an alias costs.
                if marks:
                    tagged += _number_extra(e[7], tag, e[6], v, parse_float is not None)
                add(v)
                a = e[4]
                if a is not None:
                    anchors[a] = v
                    name_cost = node_cost(None, anchor=a)
                    tagged += name_cost
                    held[a] = name_cost if tag is None else name_cost + tag_cost
                    held[a] += _number_extra(e[7], tag, e[6], v, parse_float is not None)
            elif k == MAP_END or k == SEQ_END:  # noqa: SIM109 (hot loop)
                closed += 1
                buf = cur
                cur, e0 = pop()
                add = cur.append
                if k == MAP_END:
                    if merge_seen:
                        v = merge_map(buf, e0, e, events, info, wide, intern_key, make_map)
                    else:
                        v = make_map(buf, e0, e, events, info, wide, intern_key)
                else:
                    v = buf
                tag = e0[4]
                if tag is not None:
                    if collisions is not None and tagged_collides(tag, v, collisions):
                        raise Fail(MESSAGE, "limit", e0[2])
                    made = tag_collection(tag, v, k == MAP_END, e0)
                    # Only what an anchored node holds is ever asked for again.
                    if hooks is not None and anchors and made is not v and type(made) not in _PLAIN:
                        _record_made(info, made, *_measure(v, info)[:3])
                    v = made
                add(v)
                a = e0[3]
                # An alias means the latest node of that name; one defined inside this node
                # (a redefinition) already took the name over.
                if a is not None and anchors[a] is _OPEN:
                    anchors[a] = v
                    held[a] = tagged - marks.pop(id(e0))
                    if type(v) in _COLLECTIONS:  # a tag hook may have made it something else
                        _measure(v, info)
            elif k == MAP_START or k == SEQ_START:  # noqa: SIM109 (hot loop)
                push((cur, e))
                cur = []
                add = cur.append
                a = e[3]
                if a is not None:
                    anchors[a] = _OPEN
                    marks[id(e)] = tagged
                    tagged += node_cost(None, anchor=a)
                if e[4] is not None:
                    tagged += node_cost(None, e[4], text, e[1])
                    if costs and (cost := costs.get(id(e[4]))):
                        charged_bytes += cost[0]
                        all_bytes += cost[0]
                        if all_bytes > bfloor:
                            _check_tag(text, extent, charged_bytes, e[1], bf, bfloor)
                            _check_tag(text, stream, all_bytes, e[1], bf, bfloor, _SHARED)
            elif k == ALIAS:
                v = anchors.get(e[3], missing)
                if v is _OPEN:
                    raise Fail(f"alias *{e[3]} refers to a node that contains it", "syntax")
                if v is missing:
                    raise Fail(f"alias *{e[3]} has no anchor", "syntax")
                if v is MERGE:
                    raise Fail("an alias to a merge key cannot be constructed", "construct")
                ent = info.get(id(v))
                if ent is None:
                    nodes, size, height = 1, value_bytes(v), 0
                else:
                    nodes, size, height = ent[0], ent[1], ent[2]
                # The shared object nests as deep as the anchored one, wherever it is used.
                if depth is not None and len(stack) + height > depth:
                    raise Fail(f"alias nests deeper than the limit of {depth}", "limit")
                # What a copy would hold: loading is cheap because of the sharing, but whoever
                # walks the result (a dump, a comparison) pays for the expansion.
                charged_nodes += nodes
                extra = held[e[3]]
                size += extra
                tagged += extra
                charged_bytes += size
                all_nodes += nodes
                all_bytes += size
                own = i - doc_i - closed
                if charged_nodes > max(nf * own, nfloor):
                    raise Fail("alias expansion exceeds the node limit", "limit")
                if all_bytes > bfloor and extent.over(charged_bytes, e[1], bf, bfloor):
                    raise Fail("alias expansion exceeds the byte limit", "limit")
                # The document has room; now what the whole stream has taken.
                if all_nodes > max(nf * (past_nodes + own), nfloor):
                    raise Fail(shared_budget_message("alias_nodes"), "limit")
                if all_bytes > bfloor and stream.over(all_bytes, e[1], bf, bfloor):
                    raise Fail(shared_budget_message("alias_bytes"), "limit")
                add(v)
            elif k == DOC_START:
                if docs and not multi:
                    raise Fail(
                        "the stream holds more than one document; "
                        "use loads_all (load_all for a file)",
                        "other",
                        e[1],
                    )
                anchors = {}
                info = {}
                if hooks is not None:
                    info[_OURS] = (0, 0, 0, ours)
                wide.clear()
                cur = []
                add = cur.append
                doc_i, doc_start, closed = i, e[1], 0
                charged_nodes = charged_bytes = tagged = 0
                extent = Extent(text, doc_start)
                if not shared:  # the stream's counts then never say more than the document's
                    past_nodes = all_nodes = all_bytes = 0
            elif k == DOC_END:
                docs.append(cur[0] if cur else None)
                past_nodes += i - doc_i - closed - 1
        while partial and stack:
            # The input broke off inside collections: check what they hold so far.
            buf = cur
            cur, e0 = pop()
            if e0[0] == MAP_START:
                make_map(buf[: len(buf) // 2 * 2], e0, e0, events, info, wide, intern_key)
    except Fail as exc:
        if exc.offset is None:
            exc.offset = _offset(e)
        raise
    return docs


_FREE = (0, "")
# A tag that fits its document but not what aliases and tags have taken of the stream.
_SHARED = shared_budget_message("alias_bytes")
# What a hook can return without being remembered: a value that says its own size.
_PLAIN = frozenset({str, int, float, bool, type(None), bytes})


def _check_tag(
    text: str,
    extent: Extent,
    spent: int,
    node: int,
    factor: int,
    floor: int,
    message: str = TAG_LIMIT_MESSAGE,
) -> None:
    """Refuse the tag of the node whose properties begin at ``node`` if aliases and tags
    together are past the budget of the text read up to the end of that tag."""
    at, end = tag_span(text, node)
    if extent.over(spent, end, factor, floor):
        raise Fail(message, "limit", at)


def _offset(e: tuple) -> int:
    """Where a node's own text starts (after its tag and anchor)."""
    if e[0] == SCALAR:
        return e[2]
    return e[1] if len(e) > 1 and isinstance(e[1], int) else 0


def _record_made(info: dict, made: Any, nodes: int, size: int, height: int) -> None:
    """What an alias to ``made``, the result of a hook, is charged: that of the node it was made
    from, or of what it holds if that is more. A hook may hand out one object for several nodes;
    it costs as much as the largest."""
    if type(made) in _COLLECTIONS:
        _measure(made, info)
    old = info.get(id(made))
    if old is not None:
        nodes, size, height = max(nodes, old[0]), max(size, old[1]), max(height, old[2])
    info[id(made)] = (nodes, size, height, made)


# Where ``info`` keeps the tagged values whose tags are already counted (no object has this id).
_OURS = -1


def _measure(root: Any, info: dict[int, tuple[int, int, int, Any]]) -> tuple[int, int, int, Any]:
    """Nodes, bytes of text and height of ``root`` as a copy would hold them.

    Shared parts count each time they are used, but are measured once (``info`` remembers every
    collection it has seen), and the walk keeps its own stack, so a bomb costs its document's
    size and depth is no limit."""
    ent = info.get(id(root))
    if ent is not None:
        return ent
    work = [root]
    entered: set[int] = set()  # on the way down: what a hook made may hold itself
    while work:
        obj = work[-1]
        if id(obj) in info:
            work.pop()
            continue
        t = type(obj)
        if t is list or t is tuple:
            kids: Any = obj
        elif t is dict:
            kids = [*obj, *obj.values()]
        elif t is FrozenMapping:
            kids = [*obj._items, *obj._items.values()]
        elif t is set or t is frozenset:
            kids = list(obj)
        else:  # Tagged: the tag is no node of its own
            kids = (obj.value,)
        waiting = [
            c
            for c in kids
            if type(c) in _COLLECTIONS and id(c) not in info and id(c) not in entered
        ]
        if waiting:
            entered.add(id(obj))
            work.extend(waiting)
            continue
        work.pop()
        if t is Tagged:
            c = obj.value
            sub = info.get(id(c)) if type(c) in _COLLECTIONS else None
            nodes, size, height = (1, value_bytes(c), 0) if sub is None else sub[:3]
            # A tag that a hook put there is text nothing else has counted.
            ours = info.get(_OURS)
            if ours is not None and id(obj) not in ours[3]:
                size += text_bytes(obj.tag)
            info[id(obj)] = (nodes, size, height, obj)
            continue
        nodes = 1
        size = 0
        height = 0
        for c in kids:
            sub = info.get(id(c))  # a collection, or what a hook made of a node
            if sub is None:
                nodes += 1
                size += value_bytes(c)
            else:
                nodes += sub[0]
                size += sub[1]
                if sub[2] > height:
                    height = sub[2]
        info[id(obj)] = (nodes, size, height + 1, obj)
    return info[id(root)]


def _tag_collection(tag: str, v: Any, is_map: bool, e0: tuple) -> Any:
    """Apply the tag of a collection: the Core collection tags are transparent."""
    if tag == "!":
        return v
    want = COLLECTION_OK.get(tag)
    if want is not None:
        if want == (1 if is_map else 0):
            return v
        kind = "mapping" if is_map else "sequence"
        raise Fail(f"the tag {tag} does not fit a {kind}", "syntax", e0[2])
    if tag in _WRONG_COLLECTION:
        raise Fail(f"the tag {tag} cannot be put on a collection", "syntax", e0[2])
    return Tagged(tag, v)


class WideKeys(dict):
    """The floats read so far that a double cannot hold, by identity, and which keys of which
    mapping are written as one. The second is worked out only when a key looks like one of the
    floats: always a real one on CPython, but on PyPy perhaps only equal to one."""

    events: list | None = None

    def is_key(self, events: list[tuple], e0: tuple, index: int, count: int) -> bool:
        """Whether the ``index``-th of the ``count`` keys of the mapping begun by ``e0`` is a
        float that a double cannot hold."""
        if self.events is not events:
            self.events, self.keys_of = events, _wide_keys(events)
        keys = self.keys_of.get(id(e0))
        if keys is not None and count < len(keys):
            keys = [k for k in keys if k is not None] or keys  # ``<<`` entries were merged
        # A node a callback made has no events to ask.
        return keys is None or index >= len(keys) or bool(keys[index])


def _wide_keys(events: list[tuple]) -> dict[int, list]:
    """For every mapping, by the identity of its first event: for each key, whether it writes a
    number that is not zero, or None for a merge key. One pass over the events."""
    found: dict[int, list] = {}
    anchors: dict[str, bool] = {}
    stack: list[list | None] = []  # per open collection: [keys, items seen] of a mapping
    for e in events:
        kind = e[0]
        if kind in (MAP_END, SEQ_END):
            stack.pop()
            continue
        if kind == SCALAR:
            written: bool | None = written_nonzero(e[7])
            if e[4] is not None:
                anchors[e[4]] = written
            if e[7] == "<<" and (
                e[6] == ":" if e[5] is None else e[5] == "tag:yaml.org,2002:merge"
            ):
                written = None
        elif kind == ALIAS:
            written = anchors.get(e[3], False)
        elif kind in (MAP_START, SEQ_START):
            written = False
        else:
            if kind == DOC_END:
                anchors.clear()
            continue
        if stack and (top := stack[-1]) is not None:
            if not top[1] & 1:
                top[0].append(written)
            top[1] += 1
        if kind == MAP_START:
            found[id(e)] = keys = []
            stack.append([keys, 0])
        elif kind == SEQ_START:
            stack.append(None)
    return found


def _map(buf, e0, e_end, events, info, wide, intern_key, cap=None):
    """The dict of a mapping from its alternating keys and values."""
    ks = buf[0::2]
    vs = buf[1::2]
    if len(ks) != len(vs):
        raise Fail("a mapping key has no value", "syntax", e_end[1])
    try:
        if not wide and (cap is None or len(ks) <= FREE or {*map(type, ks)} == {str}):
            if {*map(type, ks)} == {str}:
                ks = list(map(intern_key, ks, ks))
            d = dict(zip(ks, vs, strict=True))
            if len(d) == len(ks):
                return d
    except TypeError:
        pass  # an unhashable key: a collection, frozen below
    except RecursionError:
        raise _too_deep(events, e0, 0) from None
    return _map_slow(ks, vs, e0, events, info, wide, cap=cap)


def _too_deep(events, e0, index: int) -> Fail:
    return Fail(
        "a mapping key is nested too deeply to compare",
        "limit",
        _key_offset(events, e0, index),
    )


def _map_slow(ks, vs, e0, events, info, wide, strict=True, cap=None):
    """A mapping with keys that need care: collections to freeze, and equal-looking keys."""
    for i, k in enumerate(ks):
        t = type(k)
        if t is set:
            ks[i] = frozenset(k)
        elif t is list or t is dict or (t is Tagged and k._hash is None):
            # Aliases were charged when they were read, so the copy is not charged again.
            if _measure(k, info)[2] > KEY_DEPTH:
                raise Fail(
                    f"a mapping key nests deeper than {KEY_DEPTH} levels",
                    "limit",
                    _key_offset(events, e0, i),
                )
            ks[i] = freeze(k, sys.maxsize, sys.maxsize)[0]
    if cap is not None and len(ks) > FREE:
        _check_keys(ks, events, e0, cap)
    d: dict[Any, Any] = {}
    for i, k in enumerate(ks):
        if wide and type(k) is float and id(k) in wide and wide.is_key(events, e0, i, len(ks)):
            raise Fail(
                "a float key is outside the range of a double and cannot be told apart "
                "from its neighbours there",
                "limit",
                _key_offset(events, e0, i),
            )
        if not strict:
            try:
                d[k] = vs[i]
            except RecursionError:
                raise _too_deep(events, e0, i) from None
            continue
        try:
            seen = k in d
            if seen:
                prev = next(p for p in d if p is k or p == k)
        except RecursionError:
            raise _too_deep(events, e0, i) from None
        if seen:
            where = _key_offset(events, e0, i)
            if type(prev) is type(k):
                raise Fail("the mapping has a duplicate key", "duplicate-key", where)
            raise Fail(
                "two keys are different in YAML but equal in Python (1, 1.0 and true), "
                "so they cannot share a dict; quote one of them to make it a string",
                "other",
                where,
            )
        try:
            d[k] = vs[i]
        except RecursionError:
            raise _too_deep(events, e0, i) from None
    return d


def _check_keys(ks: list, events: list[tuple], e0: tuple, cap: int) -> None:
    """``Limits.key_collisions``, before the dict of a mapping's keys is built."""
    try:
        index = colliding_key(ks, cap)
    except RecursionError:
        raise _too_deep(events, e0, 0) from None
    if index is not None:
        raise Fail(MESSAGE, "limit", _key_offset(events, e0, index))


class _EmptyKey(int):
    """The offset of an empty key as its event has it, with the event's index: the report looks
    at the text for where the key is."""

    event: int


def _key_offset(events: list[tuple], e0: tuple, index: int) -> int:
    """The offset of the ``index``-th key of the mapping that began with event ``e0``.

    Only an error path asks, so it finds the mapping by walking the events again."""
    pos = next(i for i, ev in enumerate(events) if ev is e0)
    depth = 0
    item = 0
    for i, ev in enumerate(islice(events, pos + 1, None), pos + 1):
        kind = ev[0]
        if kind in (MAP_END, SEQ_END):
            if depth == 0:
                break
            depth -= 1
            continue
        if depth == 0:
            if item == 2 * index:
                if kind == SCALAR and ev[2] == ev[3] and ev[6] == ":":
                    off = _EmptyKey(ev[2])
                    off.event = i
                    return off
                return ev[1] if kind == ALIAS else ev[2]
            item += 1
        if kind in (MAP_START, SEQ_START):
            depth += 1
    return e0[1]


def _map_last_wins(buf, e0, e_end, events, info, wide, intern_key, cap=None):
    """The dict of a mapping where a repeated key keeps its last value (PyYAML's behaviour)."""
    ks = buf[0::2]
    vs = buf[1::2]
    if len(ks) != len(vs):
        raise Fail("a mapping key has no value", "syntax", e_end[1])
    try:
        if {*map(type, ks)} == {str}:
            ks = list(map(intern_key, ks, ks))
        if cap is None or len(ks) <= FREE or {*map(type, ks)} == {str}:
            return dict(zip(ks, vs, strict=True))
    except TypeError:
        pass  # an unhashable key: a collection, frozen below
    except RecursionError:
        raise _too_deep(events, e0, 0) from None
    return _map_slow(ks, vs, e0, events, info, wide, False, cap)


def _map_merging(buf, e0, e_end, events, info, wide, intern_key, own_map=None, cap=None):
    """A mapping that holds ``<<`` keys: the merged entries come first, the mapping's own
    entries replace theirs. In a list of mappings the first one wins.

    ``own_map`` builds the mapping's own entries; with the strict builder (YAML 1.2) a repeated
    key is an error, ``<<`` included. The YAML 1.1 rules let the last one win."""
    if len(buf) % 2:
        raise Fail("a mapping key has no value", "syntax", e_end[1])
    strict = own_map is _map or getattr(own_map, "func", None) is _map
    merges: list[dict] = []
    own: list[Any] = []
    seen_merge = False
    for i in range(0, len(buf), 2):
        if buf[i] is not MERGE:
            own.append(buf[i])
            own.append(buf[i + 1])
            continue
        if strict and seen_merge:
            raise Fail(
                "the mapping has a duplicate key", "duplicate-key", _key_offset(events, e0, i // 2)
            )
        seen_merge = True
        v = buf[i + 1]
        found = reversed(v) if type(v) is list else (v,)
        for m in found:
            if type(m) is not dict:
                raise Fail(
                    "expected a mapping or list of mappings for merging",
                    "construct",
                    _key_offset(events, e0, i // 2),
                )
            merges.append(m)
    merged: dict = {}
    if cap is None:
        for m in merges:
            merged.update(m)
    mine = (own_map or _map_last_wins)(own, e0, e_end, events, info, wide, intern_key)
    if cap is not None:
        # The merged dict has the keys of every source.
        if colliding_key([k for m in (*merges, mine) for k in m], cap) is not None:
            raise Fail(MESSAGE, "limit", e0[1])
        for m in merges:
            merged.update(m)
    merged.update(mine)
    # What an alias to this mapping stands for is the mapping as written, merged sources
    # included: that is what a copy of the text would hold, and what the budget must charge.
    nodes, size, height = 1, 0, 0
    for c in buf:
        if c is MERGE:
            nodes += 1
            continue
        sub = _measure(c, info) if type(c) in _COLLECTIONS else None
        if sub is None:
            nodes += 1
            size += value_bytes(c)
        else:
            nodes += sub[0]
            size += sub[1]
            height = max(height, sub[2])
    info[id(merged)] = (nodes, size, height + 1, merged)
    return merged


# YAML 1.2 plus the ``<<`` merge key, for callers who ask for it: plain ``<<`` is the merge key,
# everything else reads as in the Core schema (a repeated key is still an error).
_CORE_MERGE_KEYWORDS = {**KEYWORDS, "<<": MERGE}

_SCHEMAS = {
    "core": (KEYWORDS, NUMBER_START, WORD_START, number, tagged_scalar, _tag_collection, _map),
    "core-merge": (
        _CORE_MERGE_KEYWORDS, NUMBER_START, WORD_START | {"<"}, number, tagged_scalar,
        _tag_collection, _map,
    ),
    "yaml11": (
        KEYWORDS11, NUMBER_START11, WORD_START11, number11, tagged_scalar11, tag_collection11,
        _map_last_wins,
    ),
    "text": (
        {}, frozenset(), frozenset(), number, tagged_scalar_text, tag_collection_text,
        _map_last_wins,
    ),
}  # fmt: skip
