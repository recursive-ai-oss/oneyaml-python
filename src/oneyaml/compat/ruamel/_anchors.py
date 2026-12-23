"""Anchors and aliases of a loaded document, when the tree no longer agrees with them.

In the loaded tree an alias and its anchor are one object, or for a scalar two equal values. A
program may replace one and keep the other, while an edit of the document keeps the anchor on
the new value, so that every alias reads it too. Before the tree's changes are written, each
alias that would then read something else than the tree holds there is dealt with:

* when another alias, or nothing else, still reads the anchored node, the old value is written
  in place of the alias;
* when the node is replaced or removed and no alias is to read what takes its place, the anchor
  moves to the first alias that holds the old value, and the later aliases go on reading it, as
  ruamel.yaml writes it.

The changes of the text are small splices: everything else keeps its bytes.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, NamedTuple

from ... import Limits
from ..._document import _prepared, _write, parse
from ..._errors import make_error
from ..._pure import _edit as E
from ..._pure import _tree as T
from ..._pure._handle import parse as parse_rows
from ..._styles import Flow
from ..._types import Tagged
from ._apply import _Same, aligned, in_order, same_scalar
from ._emit import _flow_leaf, to_plain
from .comments import own
from .scalarstring import ScalarString

_GONE = object()  # no place in the tree corresponds to this one

# ---- text --------------------------------------------------------------------------------------


def _rows(doc: Any, d: int) -> tuple[Any, Any]:
    """The pure editor's reading of the document's text: the stream and document ``d``."""
    twin = parse_rows(bytes(doc), Limits.none())
    return twin, twin._p.docs[d]


def _strip(rows: Any, row: int) -> tuple[int, int, str]:
    """The splice that takes the anchor off the node in ``row``."""
    text = rows.text
    a = text.index("&" + rows.anc[row], rows.ps[row])
    b = a + 1 + len(rows.anc[row])
    while b < len(text) and text[b] in " \t":
        b += 1
    if b >= len(text) or text[b] in "\r\n":
        while a and text[a - 1] in " \t":
            a -= 1
        if a == 0 or text[a - 1] in "\r\n":  # it had a line to itself
            b = E.next_line(text, b)
    return a, b, ""


def _put(rows: Any, row: int, name: str) -> tuple[int, int, str]:
    """The splice that gives the node in ``row``, which has no anchor, the anchor ``name``."""
    text = rows.text
    mark = "&" + name
    at = rows.ps[row]
    if at == rows.st[row] and rows.kind[row] in (T.K_MAP, T.K_SEQ) and rows.sty[row] == "b":
        # Properties of a block collection stand on the line before its first entry.
        end = at
        while end and text[end - 1] in " \t\r\n":
            end -= 1
        newline = "\n" in text[end:at] or "\r" in text[end:at]
        if newline and end and text[end - 1] in ":-":
            line = text[E.line_start(text, end) : end]
            if "#" not in line:
                return end, end, " " + mark
        column = E.col(text, at)
        if E.only_blanks_before(text, at):
            return at, at, mark + E.doc_break(rows, at) + " " * column
        # "- a: 1": the collection moves to the next line, at the column it has.
        return at, at, mark + E.doc_break(rows, at) + " " * column
    if at and text[at - 1] not in " \t\r\n[{,\ufeff":
        mark = " " + mark
    if at < len(text) and text[at] not in " \t\r\n,]}":
        mark += " "
    return at, at, mark


def _spliced(doc: Any, twin: Any, rows: Any, splices: list, limits: Limits) -> Any:
    """A document of the text with ``splices`` made in the one ``rows`` reads."""
    text = rows.text
    for a, b, new in sorted(splices, reverse=True):
        text = text[:a] + new + text[b:]
    rows.text = text
    return parse(twin.emit(), limits=limits)


def _locate(rows: Any, path: list) -> Any:
    return E.locate(rows, path, view=True, follow=False)


# ---- aliases -----------------------------------------------------------------------------------


class _Place(NamedTuple):
    path: list
    key: bool  # a mapping key (``path`` is that of its entry)
    before: Any  # what the document reads here
    after: Any  # what the tree holds here, or _GONE


def _places(rows: Any, orig: Any, cur: Any, same: Any) -> dict[int, _Place]:
    """The place of every anchored node and alias, by row, in document order."""
    found: dict[int, _Place] = {}
    stack: list[tuple] = [(0, orig, cur, [])]
    while stack:
        r, o, c, path = stack.pop()
        if rows.anc[r] is not None or rows.kind[r] == T.K_ALIAS:
            found[r] = _Place(path, False, o, c)
        kind = rows.kind[r]
        if kind not in (T.K_MAP, T.K_SEQ):
            continue
        if isinstance(o, Tagged):
            c = c.value if c is not _GONE and same_scalar(c, o) else _GONE
            o = o.value
        kids: list[tuple] = []
        if kind == T.K_MAP:
            keys = list(o)
            c = own(c) if isinstance(c, Mapping) else c
            stable = in_order(keys, list(c)) if isinstance(c, Mapping) else set()
            for (kr, vr), k in zip(E.members(rows, r), keys, strict=True):
                entry = [*path, k]
                if rows.anc[kr] is not None or rows.kind[kr] == T.K_ALIAS:
                    found[kr] = _Place(entry, True, k, k if k in stable else _GONE)
                kids.append((vr, o[k], c[k] if k in stable else _GONE, entry))
        else:
            seq = isinstance(c, (list, tuple))
            at = aligned(c, o, same) if seq else [None] * len(o)
            for i, (vr, j) in enumerate(zip(E.items(rows, r), at, strict=True)):
                kids.append((vr, o[i], _GONE if j is None else c[j], [*path, str(i)]))
        stack.extend(reversed(kids))
    return dict(sorted(found.items()))


def _set(doc: Any, d: int, path: list, value: Any, flow: bool) -> None:
    core = doc._core
    plain = to_plain(value, styled=True)
    if flow and type(plain) in (dict, list):
        plain = Flow(plain)
    prepared = _prepared(core, plain)

    def edit(h: Any, since: int | None) -> bool:
        h.set(d, path, prepared)
        return True

    with core.lock:
        _write(core, prepared, edit)


def read_rows(doc: Any) -> list:
    """The pure editor's reading of each document of ``doc``."""
    return parse_rows(bytes(doc), Limits.none())._p.docs


def settle_aliases(
    doc: Any, d: int, rows: Any, cur: Any, orig: Any, limits: Limits
) -> tuple[Any, set]:
    """Rewrite the aliases of document ``d`` that would not read what ``cur`` holds in their
    place. ``rows`` is the reading of document ``d``: what was written to other documents does
    not change it. Returns the document, which may be a new one, and the paths of the aliases
    that are left: what is there is what their anchor will hold, so nothing is to be written
    there."""
    same = _Same()
    targets = T.alias_map(rows)
    if not targets:
        return doc, set()
    places = _places(rows, orig, cur, same)
    groups: dict[int, list[int]] = {}
    for alias, target in sorted(targets.items()):
        if target in places and alias in places:
            groups.setdefault(target, []).append(alias)
    follow: set = set()
    values: dict[int, tuple[Any, bool]] = {}  # alias -> the value to write, whether in flow style
    moves: list[tuple[int, int | None]] = []  # anchored node -> the alias that takes its anchor
    for target, aliases in groups.items():
        node = places[target]
        new = node.after
        replaced = new is _GONE or not same(node.before, new)
        live = [a for a in aliases if places[a].after is not _GONE]

        differ: dict[int, Any] = {}
        for a in live:
            place = places[a]
            if not place.key:
                if new is _GONE or not same(place.after, new):
                    differ[a] = place.after
            # A key stays as it is for as long as its entry does.
            elif new is _GONE or not same_scalar(node.before, new):
                differ[a] = place.before

        first = None
        if replaced and len(differ) == len(live):
            first = next((a for a, v in differ.items() if same(v, node.before)), None)
        flow = rows.kind[target] in (T.K_MAP, T.K_SEQ) and rows.sty[target] != "b"
        held = None if first is None else differ[first]
        move = first is not None or (new is _GONE and len(differ) + len(live) < 2 * len(aliases))
        if move:
            moves.append((target, first))
        for a in aliases:
            place = places[a]
            if place.after is _GONE:
                # A key that goes is still looked up by its text until it is gone, and an
                # alias ahead of the anchor's new place would be left pointing at nothing.
                if place.key and replaced:
                    values[a] = (place.before, False)
                elif move and (first is None or a < first):
                    values[a] = (None, False)
            elif a in differ and not (first is not None and a != first and same(differ[a], held)):
                # A copy of the old value keeps the flow style it was written in.
                values[a] = (differ[a], flow and same(differ[a], node.before))
            elif not place.key:
                follow.add(tuple(place.path))

    if not values and not moves:
        return doc, follow
    for a, (value, flow) in values.items():
        if not places[a].key:
            _set(doc, d, places[a].path, value, flow)

    # Keys and anchors are changed in the text, all at once: no alias is ever without its
    # anchor, and every path is found while the keys are as the tree knows them.
    twin, rows = _rows(doc, d)
    splices = []
    for a, (value, _) in values.items():
        if places[a].key:
            row = _locate(rows, places[a].path).key
            splices.append((rows.ps[row], rows.en[row], _key_text(value)))
    for target, first in moves:
        node = places[target]
        loc = _locate(rows, node.path)
        row = loc.key if node.key else loc.row
        name = rows.anc[row]
        splices.append(_strip(rows, row))
        if first is not None:
            loc = _locate(rows, places[first].path)
            splices.append(_put(rows, loc.key if places[first].key else loc.row, name))
    if splices:
        doc = _spliced(doc, twin, rows, splices, limits)
    return doc, follow


def _key_text(value: Any) -> str:
    if value is not None and not isinstance(value, (str, int, float)):
        raise make_error("a key that is an alias of a collection cannot be written out")
    return _flow_leaf(value)


# ---- anchors set on the tree -------------------------------------------------------------------


def asked_anchors(root: Any) -> list[tuple[list, str, bool]]:
    """``(path, name, write)`` for the containers and strings of the tree that were given an
    anchor name, at their first place. As ruamel.yaml does, an anchor is written when the object
    is held more than once or was asked for with ``always_dump``; otherwise it is left out."""
    held: dict[int, int] = {}
    asked: list[tuple[tuple | None, Any, str, bool]] = []
    # A path is a chain (the path to the parent, the step), spelled out only for what is asked:
    # data built by a program may be nested very deeply.
    stack: list[tuple[Any, tuple | None]] = [(root, None)]
    while stack:
        node, path = stack.pop()
        if isinstance(node, ScalarString):
            name, always = node.anchor, node.always_dump
        elif isinstance(node, (dict, list, tuple)):
            x = getattr(node, "_x", None)
            name, always = (None, False) if x is None else (x.anchor, x.always_dump)
        else:
            continue
        held[id(node)] = held.get(id(node), 0) + 1
        if held[id(node)] > 1:
            continue
        if name is not None:
            asked.append((path, node, name, always))
        if isinstance(node, dict):
            node = own(node)
            for k in node:
                if isinstance(k, ScalarString) and k.anchor is not None and k.always_dump:
                    raise make_error("an anchor cannot be written on a mapping key")
            stack.extend(reversed([(v, (path, k)) for k, v in node.items()]))
        elif isinstance(node, (list, tuple)):
            stack.extend(reversed([(v, (path, str(i))) for i, v in enumerate(node)]))
    return [
        (_spelled(path), name, always or held[id(node)] > 1) for path, node, name, always in asked
    ]


def _spelled(path: tuple | None) -> list:
    steps = []
    while path is not None:
        path, step = path
        steps.append(step)
    return steps[::-1]


def write_anchors(doc: Any, d: int, asked: list, limits: Limits) -> Any:
    """Give the nodes of document ``d`` the anchors ``asked`` for; aliases follow a new name."""
    if not asked:
        return doc
    twin, rows = _rows(doc, d)
    targets = T.alias_map(rows)
    splices: list[tuple[int, int, str]] = []
    for path, name, write in asked:
        row = _locate(rows, path).row
        row = targets.get(row, row)
        old = rows.anc[row]
        if old == name and write:
            continue
        if old is not None:
            a, b, new = _strip(rows, row)
            if not write:
                splices.append((a, b, new))
                continue
            a = rows.text.index("&" + old, rows.ps[row])
            splices.append((a, a + 1 + len(old), "&" + name))
            splices.extend(
                (rows.st[alias], rows.en[alias], "*" + name)
                for alias, target in targets.items()
                if target == row
            )
        elif write:
            splices.append(_put(rows, row, name))
    if not splices:
        return doc
    out = _spliced(doc, twin, rows, splices, limits)
    again = _rows(out, d)[1]
    if T.alias_map(again) != targets:
        raise make_error("an anchor name set on the data is also used for another node")
    return out
