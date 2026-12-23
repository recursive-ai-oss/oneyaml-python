"""Make a document match the data that was loaded from it, touching only what differs.

``edit_document`` compares a tree (what the program holds now) with the document's own value and
turns the differences into edits: a changed scalar is set, a new key inserted where it is in its
mapping, a removed key or item deleted, a new sequence item inserted. The document picks the
layout of every new piece from its neighbours, and everything else keeps its bytes. Comments
set on the tree are written last.

A mapping whose keys were reordered costs more: the keys that moved are removed and written again
where they now are, so the comments attached to them are not kept.
"""

from __future__ import annotations

from bisect import bisect_left
from collections.abc import Callable, Mapping
from datetime import date, datetime
from typing import Any, NamedTuple

from ..._document import _PURE_KEYS, _comment_text, _prepared, _through_pure, _write
from ..._errors import YAMLError, make_error
from ..._types import FrozenMapping, Tagged
from ._emit import style_wrapper, to_plain
from .comments import CommentedMap, CommentedSeq, own
from .timestamp import written

_MISSING = object()


def _kind(v: Any) -> str:
    """The kind of a scalar for comparing a tree with a document: ``1`` and ``True`` differ."""
    if v is None:
        return "n"
    if isinstance(v, bool):
        return "b"
    if isinstance(v, int):
        return "i"
    if isinstance(v, float):
        return "f"
    if isinstance(v, str):
        return "s"
    if isinstance(v, datetime):
        return "t"
    if isinstance(v, date):
        return "d"
    return type(v).__name__


def same_scalar(a: Any, b: Any) -> bool:
    if a is b:
        return True
    kind = _kind(a)
    if kind != _kind(b):
        return False
    if kind == "t":
        return written(a) == written(b)  # equal instants may be written differently
    if a == b:
        return kind != "f" or a != 0 or str(a) == str(b)  # 0.0 and -0.0
    return a != a and b != b  # two NaNs


def _coll(v: Any) -> str | None:
    if isinstance(v, Mapping):
        return "m"
    if isinstance(v, (list, tuple)):
        return "s"
    return None


_STYLE_NAMES = {
    "Literal": "literal",
    "Folded": "folded",
    "SingleQuoted": "single-quoted",
    "DoubleQuoted": "double-quoted",
    "Plain": "plain",
}


def plan(
    cur: Any,
    orig: Any,
    style_of: Callable[[list], str] | None = None,
    follow: frozenset | set = frozenset(),
) -> list[tuple]:
    """The edits that turn ``orig`` (the document's value) into ``cur``, in an order that keeps
    every path valid: scalar sets first, then structure edits from the deepest level up.

    An edit is ``("set", path, value)``, ``("insert", path, index, value)``,
    ``("insert_entry", path, index, key, value)`` or ``("remove", path)``; a path is a list of
    mapping keys and sequence indexes as text. ``style_of`` reads the style of a node of the
    document, so that a scalar given another style is written again. Nothing is written at the
    paths in ``follow``: those are aliases that will read what the tree holds there.
    """
    sets: list[tuple] = []
    structure: list[tuple[int, list[tuple]]] = []  # (depth, ops of one container)
    ck, ok = _coll(cur), _coll(orig)
    if ck != ok or ck is None:
        if not same_scalar(cur, orig) or ck is not None:
            sets.append(("set", [], cur))
        return sets

    def restyled(value: Any, path: list) -> bool:
        wrapper = style_wrapper(value)
        if wrapper is None or style_of is None:
            return False
        now = style_of(path)
        return now != "alias" and now != _STYLE_NAMES[wrapper.__name__]

    seen: set[tuple[int, int]] = set()
    same = _Same()
    stack: list[tuple[Any, Any, list]] = [(cur, orig, [])]
    while stack:
        c, o, path = stack.pop()
        if (id(c), id(o)) in seen or (follow and tuple(path) in follow):
            continue  # already compared, or an alias that needs nothing written
        seen.add((id(c), id(o)))
        ops: list[tuple] = []
        kids: list[tuple] = []
        if isinstance(c, Mapping):
            _map(c, o, path, sets, ops, kids, restyled)
        else:
            _seq(c, o, path, sets, ops, kids, same, restyled)
        # Document order: an anchored node comes before its aliases, so it is the one edited.
        stack.extend(reversed(kids))
        if ops:
            structure.append((len(path), ops))
    structure.sort(key=lambda t: -t[0])
    out = [op for op in sets if tuple(op[1]) not in follow] if follow else sets
    for _, ops in structure:
        out.extend(ops)
    return out


def _compare(cv: Any, ov: Any, path: list, sets: list, stack: list, restyled: Callable) -> None:
    """One paired value: recurse into collections of the same kind, set anything else that
    differs."""
    kc, ko = _coll(cv), _coll(ov)
    if type(ov) is Tagged and isinstance(cv, str) and isinstance(ov.value, str):
        # A plain string put where a tagged one was carries no tag. A document keeps the tag
        # when a string is set over one, but not when a number is, so set a number first.
        sets.append(("set", path, 0))
        sets.append(("set", path, cv))
    elif kc is not None:
        if kc == ko:
            stack.append((cv, ov, path))
        else:
            sets.append(("set", path, cv))
    elif ko is not None or not same_scalar(cv, ov) or restyled(cv, path):
        sets.append(("set", path, cv))


def _map(
    c: Mapping, o: dict, path: list, sets: list, ops: list, stack: list, restyled: Callable
) -> None:
    c = own(c)
    ckeys = list(c)
    okeys = list(o)
    if ckeys == okeys:
        for k in ckeys:
            _compare(c[k], o[k], [*path, k], sets, stack, restyled)
        return
    stable = in_order(okeys, ckeys)
    for k in okeys:
        if k not in stable:
            ops.append(("remove", [*path, k]))
    last = max((i for i, k in enumerate(ckeys) if k in stable), default=-1)
    for i, k in enumerate(ckeys):
        if k in stable:
            _compare(c[k], o[k], [*path, k], sets, stack, restyled)
        elif i < last:
            # The entries before it are in place by now, so ``i`` is its position.
            ops.append(("insert_entry", path, i, k, c[k]))
        else:
            ops.append(("set", [*path, k], c[k]))


def in_order(okeys: list, ckeys: list) -> set:
    """The most keys of ``okeys`` that are in ``ckeys`` in the same order: those can stay where
    they are."""
    where = {k: i for i, k in enumerate(ckeys)}
    ends: list[int] = []  # the smallest last position of a run of each length
    tails: list[tuple] = []  # that run, as a chain (key, the run before it)
    for k in okeys:
        i = where.get(k)
        if i is None:
            continue
        n = bisect_left(ends, i)
        link = (k, tails[n - 1] if n else None)
        if n == len(ends):
            ends.append(i)
            tails.append(link)
        else:
            ends[n] = i
            tails[n] = link
    out = set()
    link = tails[-1] if tails else None
    while link is not None:
        out.add(link[0])
        link = link[1]
    return out


def _seq(
    c: Any, o: list, path: list, sets: list, ops: list, stack: list, same: Any, restyled: Callable
) -> None:
    cl, ol = len(c), len(o)
    p, s = _unchanged_ends(c, o, same)
    cm, om = cl - p - s, ol - p - s  # sizes of the differing middle
    pair = min(cm, om)
    # Items of equal value are still looked into: a string in one may have been restyled.
    for i, j in [(i, i) for i in range(p)] + [(cl - s + k, ol - s + k) for k in range(s)]:
        if _coll(c[i]) is not None or style_wrapper(c[i]) is not None:
            _compare(c[i], o[j], [*path, str(j)], sets, stack, restyled)
    for i in range(pair):
        _compare(c[p + i], o[p + i], [*path, str(p + i)], sets, stack, restyled)
    for i in range(ol - s - 1, p + pair - 1, -1):
        ops.append(("remove", [*path, str(i)]))
    for i in range(p + pair, cl - s):
        ops.append(("insert", path, i, c[i]))


def _unchanged_ends(c: Any, o: Any, same: Any) -> tuple[int, int]:
    """How many items two sequences have alike at the start and, after those, at the end."""
    cl, ol = len(c), len(o)
    p = 0
    top = min(cl, ol)
    while p < top and same(c[p], o[p]):
        p += 1
    s = 0
    while s < top - p and same(c[cl - 1 - s], o[ol - 1 - s]):
        s += 1
    return p, s


def aligned(c: Any, o: Any, same: Any) -> list[int | None]:
    """For each item of ``o``, the index in ``c`` that takes its place, or None if it goes."""
    cl, ol = len(c), len(o)
    p, s = _unchanged_ends(c, o, same)
    paired = p + min(cl, ol) - p - s
    return [i if i < paired else cl - ol + i if i >= ol - s else None for i in range(ol)]


class _Same:
    """Equality of two trees as YAML values, remembered per pair of nodes so that comparing the
    children of a chain of nested nodes again and again stays linear in the size of the data."""

    def __init__(self) -> None:
        self.memo: dict[tuple[int, int], bool] = {}

    def __call__(self, a: Any, b: Any) -> bool:
        ka, kb = _coll(a), _coll(b)
        if ka is None and kb is None:
            return same_scalar(a, b)
        if ka != kb:
            return False
        memo = self.memo
        root = (id(a), id(b))
        known = memo.get(root)
        if known is not None:
            return known
        # Post-order walk: a pair is decided once every child pair is.
        stack: list[list] = [[a, b, None]]
        memo[root] = True  # a pair met again while it is open is equal so far (cycles)
        while stack:
            fr = stack[-1]
            x, y, kids = fr
            if kids is None:
                if len(own(x)) != len(own(y)) or (ka_ := _coll(x)) != _coll(y):
                    memo[(id(x), id(y))] = False
                    stack.pop()
                    continue
                if ka_ == "m":
                    x, y = own(x), own(y)
                    if list(x) != list(y):
                        memo[(id(x), id(y))] = False
                        stack.pop()
                        continue
                    pairs = [(x[k], y[k]) for k in x]
                else:
                    pairs = list(zip(x, y, strict=True))
                kids = fr[2] = []
                for p, q in pairs:
                    kp, kq = _coll(p), _coll(q)
                    if kp is None and kq is None:
                        if not same_scalar(p, q):
                            kids.append(False)
                    elif kp != kq:
                        kids.append(False)
                    else:
                        r = memo.get((id(p), id(q)))
                        if r is None:
                            kids.append((p, q))
                        elif not r:
                            kids.append(False)
            # Resolve the children one at a time.
            while kids:
                k = kids[-1]
                if k is False:
                    kids.clear()
                    memo[(id(x), id(y))] = False
                    break
                r = memo.get((id(k[0]), id(k[1])))
                if r is None:
                    memo[(id(k[0]), id(k[1]))] = True
                    stack.append([k[0], k[1], None])
                    break
                kids.pop()
                if not r:
                    kids.clear()
                    memo[(id(x), id(y))] = False
                    break
            else:
                # every child pair equal
                stack.pop()
                continue
            if memo[(id(x), id(y))] is False:
                stack.pop()
        return memo[root]


def _check_path(path: list) -> None:
    for tok in path:
        if not (tok is None or isinstance(tok, (str, int, float, tuple, FrozenMapping))):
            raise make_error(
                f"an entry whose key is a {type(tok).__name__} cannot be edited in a document"
            )


_NO_ENTRY = object()


def edit_document(core: Any, d: int, cur: Any, orig: Any, follow: set) -> int:
    """Apply the plan to document ``d``; returns the number of edits.

    On a failure the document may hold some of the edits: the caller has marked it dirty.
    """

    def style_of(path: list) -> str:
        return core.h.info(d, path)[0]

    ops = plan(cur, orig, style_of, follow)
    # The document is this dump's alone; the lock only keeps ``lc`` from reading it in the
    # middle of an edit. It is taken for one edit at a time: reading a value of the caller's may
    # run any code, which can wait for a thread that wants the lock.
    for op in ops:
        kind, path = op[0], op[1]
        _check_path(path)
        if kind == "remove":
            with core.lock:
                core.h.remove(d, path)
            continue
        pure = kind == "insert_entry" and isinstance(op[3], _PURE_KEYS)
        value = _prepared(core, to_plain(op[-1], styled=True), pure=pure)
        if kind == "insert_entry":
            _check_path([op[3]])
            args = (op[2], op[3], value)
        else:
            args = (*op[2:-1], value)

        def edit(
            h: Any, since: int | None, kind: str = kind, path: list = path, args: tuple = args
        ) -> bool:
            getattr(h, kind)(d, path, *args)
            return True

        with core.lock:
            _write(core, value, edit, pure=pure)
    return len(ops)


def write_comments(core: Any, d: int, root: Any) -> int:
    """Write the comments set on the containers of the tree ``root`` into document ``d``, which
    already holds the tree's data; returns the number written."""
    pending: list[tuple[Any, list, Any]] = []
    seen: set[int] = set()
    stack: list[tuple[Any, list]] = [(root, [])]
    while stack:
        node, path = stack.pop()
        if id(node) in seen:
            continue
        seen.add(id(node))
        x = node._x if isinstance(node, (CommentedMap, CommentedSeq)) else None
        if x is not None and x.pending():
            pending.append(_read_comments(node, path, x))
        if isinstance(node, dict):
            inner: Any = [(v, k) for k, v in own(node).items()]
        else:
            inner = [(v, str(i)) for i, v in enumerate(node)]
        stack.extend(
            (v, [*path, k]) for v, k in reversed(inner) if isinstance(v, (dict, list, tuple))
        )
    if not pending:
        return 0
    # One pass of the editor that writes comments for all of them.
    with core.lock:
        return _through_pure(core, lambda h: sum(_write_node(h, d, p) for p in pending))


def _lines(comments: list) -> list[str]:
    """Comment texts of the padded ``# ...`` lines ruamel's methods make; blank ones are not
    written."""
    return [_comment_text(line.strip(), "a comment") for line in comments if line.strip()]


class _Comments(NamedTuple):
    """The comments to write on one container, and what placing them needs to know of it."""

    path: list
    is_map: bool
    keys: list
    start: list[str]
    before: list[tuple[int, list[str]]]  # entry index, lines
    # entry index, first key of a non-empty collection value, the key as an error names it, lines
    after: list[tuple[int, Any, str, list[str]]]
    eol: list[tuple[int, str]]


def _read_comments(node: Any, path: list, x: Any) -> _Comments:
    """Read all that is needed of the tree. Its containers and keys may be subclasses whose
    methods run any code, so this happens before the document lock is taken."""
    is_map = isinstance(node, dict)
    node = own(node)
    keys = list(node) if is_map else list(range(len(node)))
    where = {k: i for i, k in enumerate(keys)}
    before = [(where[key], _lines(lines)) for key, lines in x.before.items() if key in where]
    after = []
    for key, lines in x.after.items():
        if key not in where:
            continue
        i = where[key]
        value = node[keys[i]]
        first: Any = _NO_ENTRY
        if isinstance(value, (dict, list)) and value:
            first = next(iter(own(value))) if isinstance(value, dict) else "0"
        label = repr(key) if i + 1 == len(keys) else ""
        after.append((i, first, label, _lines(lines)))
    eol = [(where[k], _comment_text(t, "a comment")) for k, t in x.eol.items() if k in where]
    return _Comments(path, is_map, keys, _lines(x.start), before, after, eol)


def _write_node(h: Any, d: int, comments: _Comments) -> int:
    path, is_map, keys, start, before, after, eol = comments

    def entry(i: int) -> list:
        return [*path, keys[i] if is_map else str(i)]

    # Lines to add above an entry, by its path: before the existing ones and after them.
    above: dict[int, tuple[list, list]] = {}

    def place(i: int) -> tuple[list, list]:
        return above.setdefault(i, ([], []))

    for i, lines in before:
        place(i)[1].extend(lines)
    nested: list[tuple[list, list]] = []  # above the first entry of a collection value
    for i, first_key, label, lines in after:
        if first_key is not _NO_ENTRY and _block(h, d, entry(i)):
            nested.append(([*entry(i), first_key], lines))
        elif i + 1 < len(keys):
            place(i + 1)[0].extend(lines)
        else:
            raise YAMLError(
                f"there is no line after the entry {label} to write a comment on",
                category="other",
            )
    count = 0
    if start and keys:
        head = place(0)
        head[0][:0] = start
    for i, (first, last) in above.items():
        old = h.leading_comment(d, entry(i))
        kept = [] if old is None else _lines(old.split("\n"))
        if i == 0 and start and not path:
            kept = []  # the new start comment of the document takes the old one's place
        try:
            _set(h, d, entry(i), "above", first + kept + last)
        except YAMLError:
            # The first key of a mapping that starts on its item's "- " line: what goes above
            # it goes above the item.
            if i or not is_map or not path or not _is_item(h, d, path):
                raise
            old = h.leading_comment(d, path)
            kept = [] if old is None else _lines(old.split("\n"))
            _set(h, d, path, "above", kept + first + last)
        count += 1
    for target, lines in nested:
        old = h.leading_comment(d, target)
        kept = [] if old is None else _lines(old.split("\n"))
        _set(h, d, target, "above", lines + kept)
        count += 1
    for i, text in eol:
        _set(h, d, entry(i), "eol", text)
        count += 1
    return count


def _is_item(h: Any, d: int, path: list) -> bool:
    return h.kind(d, path[:-1]) == "sequence"


def _block(h: Any, d: int, path: list) -> bool:
    return h.info(d, path)[0] == "block"


def _set(h: Any, d: int, path: list, which: str, value: Any) -> None:
    _check_path(path)
    h.set_comment(d, path, {which: value})


__all__ = ["edit_document", "plan", "same_scalar", "write_comments"]
