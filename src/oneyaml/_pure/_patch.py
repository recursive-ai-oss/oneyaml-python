"""RFC 6902 patches and RFC 7396 merge patches on a lossless document.

A patch is applied to a copy of the document's row table and text, and the document takes the
result only when every operation succeeded, so a failing patch leaves it exactly as it was. The
pointer of an operation is read here (RFC 6901); the edits themselves are in ``_edit``.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from functools import partial
from typing import Any
from urllib.parse import unquote

from .._limits import _NONE
from .._types import FrozenMapping, Tagged, WideFloat
from . import _bounds as B
from . import _edit as E
from . import _runs as R
from . import _tree as T
from . import _write as W
from ._cost import text_bytes
from ._tree import K_ALIAS, K_MAP, K_SEQ, Doc

_SURROGATE = re.compile("[\ud800-\udfff]").search
# The tags and anchors before a node, with the comments between them left out.
_PROPERTY = re.compile(r"#[^\r\n]*|(\S+)").finditer
_YAML = "tag:yaml.org,2002:"
_OPS = ("add", "remove", "replace", "move", "copy", "test")
# Fewer like operations than this are made one by one: a run has to read its collection first.
_MIN_RUN = 4
# Names of one run of removals, at first: a run that takes them all is given twice as many next.
_FIRST_RUN = 1024


def parse_pointer(s: Any) -> list[str]:
    """The tokens of an RFC 6901 pointer string."""
    if not isinstance(s, str):
        raise E.refuse("patch-invalid", "a path must be a string")
    if not s.isascii() and _SURROGATE(s):
        raise E.refuse("patch-invalid", "the pointer holds a lone surrogate, which is not text")
    if s == "":
        return []
    if s[0] != "/":
        raise E.refuse("patch-invalid", f"the pointer {s!r} does not start with '/'")
    toks = s.split("/")[1:]
    if "~" in s:
        out = []
        for t in toks:
            if "~" in t:
                i = 0
                parts = []
                while True:
                    j = t.find("~", i)
                    if j < 0:
                        parts.append(t[i:])
                        break
                    parts.append(t[i:j])
                    nxt = t[j + 1 : j + 2]
                    if nxt == "0":
                        parts.append("~")
                    elif nxt == "1":
                        parts.append("/")
                    else:
                        raise E.refuse("patch-invalid", f"bad escape in the pointer {s!r}")
                    i = j + 2
                t = "".join(parts)
            out.append(t)
        return out
    return toks


class Snapshot:
    __slots__ = ("doc", "lists", "text")

    def __init__(self, doc: Doc) -> None:
        self.doc = doc
        self.text = doc.text
        self.lists = (
            doc.kind[:], doc.ps[:], doc.st[:], doc.en[:], doc.sz[:], doc.sty[:], doc.anc[:],
            doc.tag[:], doc.val[:],
        )  # fmt: skip

    def restore(self) -> None:
        d = self.doc
        d.text = self.text
        (d.kind, d.ps, d.st, d.en, d.sz, d.sty, d.anc, d.tag, d.val) = self.lists
        d.amap = None
        d.exp = None
        d.memo = None


def data_equal(a: Any, b: Any) -> bool:
    """Equality by the YAML data model under the Core schema: types must match, mappings ignore
    order, sequences do not. Keys of a mapping match only when they are strings."""
    stack = [(a, b)]
    while stack:
        x, y = stack.pop()
        tx, ty = type(x), type(y)
        if tx is dict or ty is dict:
            if tx is not dict or ty is not dict or len(x) != len(y):
                return False
            for k, v in x.items():
                if type(k) is not str or k not in y:
                    return False
                stack.append((v, y[k]))
        elif tx is list or ty is list:
            if tx is not list or ty is not list or len(x) != len(y):
                return False
            stack.extend(zip(x, y, strict=True))
        elif tx is not ty:
            return False
        elif tx is float:
            if not (x == y or (x != x and y != y)):
                return False
        elif tx is Tagged or x != y:
            return False
    return True


def strip_nulls(v: Any) -> Any:
    """A merge patch value as the data it creates: members that are null are left out."""
    if type(v) is not dict:
        return v
    out: dict = {}
    work = [(v, out)]
    while work:
        src, dst = work.pop()
        for k, x in src.items():
            if x is None:
                continue
            if type(x) is dict:
                d2: dict = {}
                dst[k] = d2
                work.append((x, d2))
            else:
                dst[k] = x
    return out


# How often a copied byte counts against the alias byte budget: a copy is held as a value while
# it is written, which takes several times its text.
_COPY_WEIGHT = 3


def _too_much() -> Exception:
    return E.refuse("limit", "the patch copies more than the alias limits allow")


def _value_size(v: Any) -> int:
    """About the bytes a scalar and what separates it from the next one take written out."""
    if isinstance(v, str):
        return text_bytes(v) + 1
    if v is None:
        return 4
    t = type(v)
    if t is bool:
        return 5
    if t is bytes:
        return len(v) * 4 // 3 + 1
    if t is WideFloat:
        return len(v.exact) + 1
    return 8


def _written_size(value: Any) -> int:
    """About the bytes a value that is copied or moved takes written out, shared parts counted
    each time: its scalars with their tags as they will be written, and a few bytes for each
    node. Indentation is left to the bound on the writing."""
    total = 0
    stack = [value]
    while stack:
        v = stack.pop()
        t = type(v)
        if t is W.Source:
            # The larger of the value and its text as the source has it, escapes and all.
            token = 0 if v.token is None else text_bytes(v.token)
            total += text_bytes(v.spelled) + max(_value_size(v.value), token)
        elif t is Tagged:
            total += text_bytes(v.tag)
            stack.append(v.value)
        else:
            total += 2
            if t is dict or t is FrozenMapping:
                stack.extend(v.keys())
                stack.extend(v.values())
            else:
                stack.extend(v)
    return total


class _CopyBounds(B.Bounds):
    """The limits of a copy or move while it writes: what the alias byte budget leaves is one
    more bound on the size of the document, so that writing stops as soon as it is passed."""

    __slots__ = ()

    def too_large(self) -> E.Refusal:
        return _too_much()  # type: ignore[return-value]


class Patcher:
    def __init__(self, doc: Doc, limits: Any) -> None:
        self.doc = doc
        self.limits = limits
        self.copied = 0
        _d, nf, nfl, bf, bfl, *_ = limits._native
        self.copy_budget = max(bf * text_bytes(doc.text), bfl)
        self.copied_nodes = 0
        self.node_budget = max(nf * len(doc.kind), nfl)
        self.skip = self.penalty = 0
        self.chunk = _FIRST_RUN

    # ---- reading -------------------------------------------------------------------------

    def read(self, tokens: list[str]) -> Any:
        loc = E.locate(self.doc, tokens)
        return T.value_of(self.doc, loc.row, self.limits, read=T.exact_scalar)

    def take(self, loc: E.Loc) -> tuple[Any, int]:
        """The value at ``loc`` and the length of the source text it stands in, aliases
        followed, having held the number of nodes it stands for to the alias budget."""
        doc = self.doc
        r = T.follow(doc, loc.row)
        n = T.expansion(doc)[0][r] if K_ALIAS in doc.kind else doc.sz[r]
        self.copied_nodes += n
        if self.copied_nodes > self.node_budget:
            raise _too_much()
        value = T.value_of(doc, loc.row, self.limits, read=_source_reader())
        return value, text_bytes(doc.text[doc.ps[r] : doc.en[r]])

    def charge(self, size: int) -> None:
        """Charge ``size`` bytes about to be written by a copy to the alias byte budget."""
        self.copied += size * _COPY_WEIGHT
        if self.copied > self.copy_budget:
            raise _too_much()

    def writing(
        self,
        spent: int,
        freed: int,
        dst: list[str],
        write: Callable[[], object],
        run: R.Appends | None = None,
    ) -> bool:
        """Run ``write``, the writing of a copy or move, and charge it for the text it adds to
        the document where that is more than the estimate already charged. The name ``dst``
        gives the new entry, and its punctuation, are the patch's own text and are free.
        ``spent`` is what had been charged before the operation, and ``freed`` the most that
        ``write`` takes away only after it has added. With ``run``, ``write`` adds to it and
        leaves the document for later: it may answer False, having written nothing, and then so
        does this."""
        doc = self.doc
        outer = doc.bounds
        # A run leaves the text alone, so only what each step adds is counted.
        before = 0 if run else B.utf8_len(doc.text)
        limited = outer is not None and outer.max_size < _NONE
        size = outer.size if limited else before
        named = B.utf8_len("/".join(dst)) + 8
        cap = size + self.copy_budget - spent + freed + named
        inner = None
        if not limited or cap < outer.max_size:
            depth, scalar = (outer.depth, outer.scalar) if outer is not None else (_NONE, _NONE)
            inner = doc.bounds = _CopyBounds(depth, cap, scalar, size)
        made = write() is not False
        if inner is not None:
            doc.bounds = outer
            if limited:
                outer.size = inner.size
        if made:
            added = B.utf8_len(run.parts[-1]) if run else B.utf8_len(doc.text) - before
            self.copied = max(self.copied, spent + added - named)
            if self.copied > self.copy_budget:
                raise _too_much()
        return made

    # ---- runs of like operations ---------------------------------------------------------

    def _due(self) -> bool:
        """Whether to try a run here: after runs that came to nothing, less and less often."""
        if self.skip:
            self.skip -= 1
            return False
        return True

    def _ran(self, done: int) -> None:
        if done < _MIN_RUN:
            self.penalty = 2 * self.penalty or 8
            self.skip = self.penalty
        else:
            self.penalty = 0

    def run(
        self,
        ops: list,
        i: int,
        name: str,
        toks: list[str],
        settle: Callable[[bool], None],
    ) -> int:
        """Make the operation ``i``, parsed as ``name`` and ``toks``, together with the
        like ones that follow it. Returns how many were made; 0 leaves it to be made alone."""
        if name == "remove":
            kind = ("remove",)
        elif name in ("add", "copy") and toks and toks[-1] == "-":
            kind = ("add", "copy")
        else:
            return 0
        last = i + _MIN_RUN - 1
        if not toks or last >= len(ops) or _like(ops[last], kind, toks) is None or not self._due():
            return 0
        doc = self.doc
        was_open = E.open_end(doc)
        try:
            loc = E.locate(doc, toks[:-1])
        except E.Refusal:
            return 0  # the operation refuses it in its own words
        if name == "remove":
            names = [toks[-1]]
            for j in range(i + 1, min(i + self.chunk, len(ops))):
                like = _like(ops[j], kind, toks)
                if like is None:
                    break
                names.append(like[2][-1])
            done, changed = R.remove_run(doc, loc, names, False)
            self.chunk = 2 * self.chunk if done == self.chunk else _FIRST_RUN
        else:
            done, changed = self._appends(ops, i, loc, toks)
        self._ran(done)
        if changed:
            settle(was_open)
        return done

    def _appends(self, ops: list, i: int, loc: E.Loc, toks: list[str]) -> tuple[int, bool]:
        doc = self.doc
        out = R.Appends.open(doc, loc)
        if out is None:
            return 0, False
        parent = toks[:-1]
        aliases = K_ALIAS in doc.kind
        found: dict[tuple, E.Loc] = {}  # where copies come from: nothing moves before close
        j = i
        try:
            while j < len(ops):
                like = _like(ops[j], ("add", "copy"), toks)
                if like is None:
                    break
                name, op, _ = like
                if name == "add":
                    if not out.add(op["value"]):
                        break
                else:
                    src = parse_pointer(op["from"])
                    # A source that the run itself changes is read after each change.
                    n = min(len(src), len(parent))
                    if aliases or src[:n] == parent[:n]:
                        break
                    at = found.get(tuple(src))
                    if at is None:
                        at = found[tuple(src)] = E.locate(doc, src)
                    r = at.row
                    # Charged as ``copy`` charges one.
                    spent, nodes = self.copied, self.copied_nodes
                    size = text_bytes(doc.text[doc.ps[r] : doc.en[r]])
                    self.charge(size)
                    value, _ = self.take(at)
                    self.charge(max(_written_size(value) - size, 0))
                    if not self.writing(spent, 0, toks, partial(out.add, value), out):
                        self.copied, self.copied_nodes = spent, nodes
                        break
                j += 1
        except E.Refusal as refusal:
            if refusal.index is None:
                refusal.index = j
            raise
        return j - i, out.close()

    # ---- the operations ------------------------------------------------------------------

    def add(self, tokens: list[str], value: Any, leaving: int = -1) -> None:
        doc = self.doc
        if not tokens:
            self.replace([], value)
            return
        ploc = E.locate(doc, tokens[:-1])
        if ploc.alias:
            raise E.refuse("refused-alias", "the path goes through an alias")
        pr = ploc.row
        k = doc.kind[pr]
        if k == K_ALIAS:
            raise E.refuse("refused-alias", "cannot add below an alias")
        last = tokens[-1]
        if k == K_MAP:
            E.insert_member(doc, ploc, last, value, leaving=leaving)
        elif k == K_SEQ:
            if last == "-":
                E.insert_item(doc, ploc, None, value)
            else:
                i = E.parse_index(last)
                if i < 0:
                    raise E.refuse("patch-path", f"{last!r} is not an index of a sequence")
                E.insert_item(doc, ploc, i, value)
        else:
            raise E.refuse("patch-path", "cannot add below a scalar")

    def replace(self, tokens: list[str], value: Any) -> None:
        loc = E.locate(self.doc, tokens)
        E.replace_value(self.doc, loc, value)

    def remove(self, tokens: list[str]) -> None:
        loc = E.locate(self.doc, tokens)
        E.remove_node(self.doc, loc)

    def test(self, tokens: list[str], value: Any) -> None:
        got = self.read(tokens)
        if not data_equal(got, value):
            raise E.refuse("patch-test", "the value is not the one expected")

    def copy(self, src: list[str], dst: list[str]) -> None:
        loc = E.locate(self.doc, src)
        # The source text first, so that a refused copy costs little; then what writing the
        # value out adds to it (what aliases stand for, above all).
        r = T.follow(self.doc, loc.row)
        spent = self.copied
        size = text_bytes(self.doc.text[self.doc.ps[r] : self.doc.en[r]])
        self.charge(size)
        value, _ = self.take(loc)
        self.charge(max(_written_size(value) - size, 0))
        self.writing(spent, 0, dst, lambda: self.add(dst, value))

    def move(self, src: list[str], dst: list[str]) -> None:
        doc = self.doc
        if src == dst:
            E.locate(doc, src)
            return
        if len(dst) > len(src) and dst[: len(src)] == src:
            raise E.refuse("patch-invalid", "a value cannot be moved into itself")
        loc = E.locate(doc, src)
        if loc.alias:
            raise E.refuse("refused-alias", "the path goes through an alias")
        spent = self.copied
        value, size = self.take(loc)
        # What is moved leaves its place, so only what writing it out adds is charged.
        self.charge(max(_written_size(value) - size, 0))
        first = loc.key if loc.key >= 0 else loc.row
        E.check_anchors_free(doc, first, loc.row + doc.sz[loc.row], None)
        # both parents mappings, and the destination not above the source: write first, so the
        # mapping never collapses to {} midway
        both_maps = (
            loc.parent >= 0
            and doc.kind[loc.parent] == K_MAP
            and dst
            and not (len(dst) < len(src) and src[: len(dst)] == dst)
            and self._parent_is_map(dst)
        )

        def write() -> None:
            if both_maps:
                # The entry that is leaving is no neighbour of the new one.
                self.add(dst, value, loc.key)
                self.remove(src)
            else:
                self.remove(src)
                self.add(dst, value)

        self.writing(spent, size if both_maps else 0, dst, write)

    def _parent_is_map(self, dst: list[str]) -> bool:
        loc = E.locate(self.doc, dst[:-1])
        r = loc.row
        if self.doc.kind[r] == K_ALIAS:
            return False
        return self.doc.kind[r] == K_MAP

    # ---- merge patch ---------------------------------------------------------------------

    def merge(self, patch: Any, settle: Callable[[bool], None]) -> None:
        """Merge ``patch`` in, as the operations it amounts to made one after the other:
        ``settle`` follows each, as in ``apply_patch``."""
        doc = self.doc
        # Steps refused because they take away an anchor that is in use: the patch may replace
        # or remove the alias later, and its members have no order.
        waiting: list[tuple[Callable[..., None], tuple, E.Refusal]] = []

        def step(edit: Callable[..., None], *args: Any) -> None:
            was_open = E.open_end(doc)
            try:
                edit(*args)
            except E.Refusal as refusal:
                if refusal.category != "refused-alias":
                    raise
                waiting.append((edit, args, refusal))
                return
            settle(was_open)

        if type(patch) is not dict:
            step(self.replace, [], patch)
            return
        work: list[tuple[list[str], dict]] = [([], patch)]
        while work:
            toks, pd = work.pop()
            loc = E.locate(doc, toks)
            r = loc.row
            if doc.kind[r] == K_ALIAS:
                raise E.refuse("refused-alias", "cannot merge into an alias")
            if loc.alias:
                raise E.refuse("refused-alias", "the path goes through an alias")
            if doc.kind[r] != K_MAP:
                # a target that is no mapping is treated as an empty one (RFC 7396)
                step(self.replace, toks, strip_nulls(pd))
                continue
            if not pd:
                continue
            deletes = []
            nested = []
            for name, val in pd.items():
                if val is None:
                    deletes.append(name)
                    continue
                v, kr = T.find_member(doc, r, name)
                if v == -2:
                    raise E.refuse("refused-ambiguous", f"more than one key reads {name!r}")
                if v == -1:
                    step(self.add, [*toks, name], strip_nulls(val))
                elif type(val) is dict:
                    nested.append(([*toks, name], val))
                else:
                    step(self.replace, [*toks, name], val)
                # rows shift after every edit: look the mapping up again
                loc = E.locate(doc, toks)
                r = loc.row
            at = 0
            while at < len(deletes):
                if len(deletes) - at >= _MIN_RUN and self._due():
                    was_open = E.open_end(doc)
                    done, changed = R.remove_run(doc, loc, deletes[at:], True)
                    self._ran(done)
                    if changed:
                        settle(was_open)
                        loc = E.locate(doc, toks)
                        r = loc.row
                    at += done
                    if done:
                        continue
                name = deletes[at]
                at += 1
                v, kr = T.find_member(doc, r, name)
                if v == -2:
                    raise E.refuse("refused-ambiguous", f"more than one key reads {name!r}")
                if v >= 0:
                    step(self.remove, [*toks, name])
                    loc = E.locate(doc, toks)
                    r = loc.row
            work.extend(reversed(nested))
        while waiting:
            again, waiting = waiting, []
            # Last first: an alias comes after its anchor, so a chain of them unwinds at once.
            for edit, args, _ in reversed(again):
                step(edit, *args)
            if len(waiting) == len(again):
                raise waiting[-1][2]


def _source_reader() -> Callable[[Doc, int, int | None, dict], W.Source]:
    """``_as_written`` for one copy or move. A node that aliases name many times is read once,
    and a tag written out in full is built once, however many nodes carry it."""
    nodes: dict[int, W.Source] = {}
    tags: dict[str, str] = {}

    def read(doc: Doc, r: int, cap: int | None, wide: dict) -> W.Source:
        node = nodes.get(r)
        if node is None:
            node = nodes[r] = _as_written(doc, r, cap, wide, tags)
        return node

    return read


def _as_written(doc: Doc, r: int, cap: int | None, wide: dict, tags: dict[str, str]) -> W.Source:
    """``exact_scalar`` for what a copy or move takes along: it is written with the quotes,
    tag and spelling it has."""
    value = T.exact_scalar(doc, r, cap, wide)
    if type(value) is Tagged:
        value = value.value
    style, tag, text = doc.sty[r], doc.tag[r], doc.val[r]
    spelled = ""
    if tag is not None:
        props = doc.text[doc.ps[r] : doc.st[r]]
        found = (m[1] for m in _PROPERTY(props) if m[1] and m[1].startswith("!"))
        spelled = next(found, "")
        # New text is read without the directives of the document: a handle they declare or
        # redefine is written out in full.
        if not _reads_alone(spelled, tag):
            spelled = tags.get(tag)
            if spelled is None:
                spelled = tags[tag] = W.tag_text(tag)
    token = block = None
    if style in "|>":
        moved = E.moved_block(doc, r, text)
        block = moved if type(moved) is W.MovedBlock else None
    else:
        token = doc.text[doc.st[r] : doc.en[r]]
        if "\n" in token or "\r" in token:
            token = None
    return W.Source(value, text, style, tag, spelled, token, block)


def _reads_alone(spelled: str, tag: str) -> bool:
    """Whether ``spelled`` names ``tag`` where no directive says what it stands for."""
    if spelled.startswith("!<"):
        return True
    if spelled.startswith("!!"):
        prefix, name = _YAML, spelled[2:]
    elif spelled.startswith("!") and "!" not in spelled[1:]:
        prefix, name = "!", spelled[1:]
    else:
        return False
    return tag in (prefix + name, prefix + unquote(name))


def check_op(i: int, op: Any) -> tuple[str, dict]:
    if not isinstance(op, dict):
        raise E.refuse("patch-invalid", "an operation must be an object")
    name = op.get("op")
    if not isinstance(name, str) or name not in _OPS:
        raise E.refuse("patch-invalid", f"unknown operation {name!r}")
    if "path" not in op:
        raise E.refuse("patch-invalid", "an operation needs a path")
    if name in ("add", "replace", "test") and "value" not in op:
        raise E.refuse("patch-invalid", f"{name} needs a value")
    if name in ("move", "copy") and "from" not in op:
        raise E.refuse("patch-invalid", f"{name} needs a from")
    return name, op


def _like(op: Any, names: tuple, toks: list[str]) -> tuple[str, dict, list[str]] | None:
    """``op`` parsed, when it is one of ``names`` on the collection that ``toks`` leads into
    (and, for appends, at its end); None otherwise, a faulty operation included."""
    try:
        name, op = check_op(0, op)
        if name not in names:
            return None
        path = parse_pointer(op["path"])
    except E.Refusal:
        return None
    if len(path) != len(toks) or path[:-1] != toks[:-1]:
        return None
    return (name, op, path) if name == "remove" or path[-1] == "-" else None


def apply_patch(
    doc: Doc,
    ops: list[dict],
    limits: Any,
    bounds: Any,
    settle: Callable[[bool], None],
) -> bool:
    """Apply ``ops`` to ``doc``; on any failure the document is as it was and the refusal
    names the operation. True when an operation other than ``test`` ran. ``settle`` is run
    after each operation that changes the document, to leave it as that operation alone would;
    it is told whether ``open_end`` held before the operation."""
    snap = Snapshot(doc)
    p = Patcher(doc, limits)
    i = 0
    doc.bounds = bounds
    try:
        after = 0  # the operations before this one have been made
        for i, op in enumerate(ops):
            if i < after:
                continue
            name, op = check_op(i, op)
            toks = parse_pointer(op["path"])
            done = p.run(ops, i, name, toks, settle)
            if done:
                after = i + done
                continue
            was_open = E.open_end(doc)
            if name == "add":
                p.add(toks, op["value"])
            elif name == "replace":
                p.replace(toks, op["value"])
            elif name == "remove":
                p.remove(toks)
            elif name == "test":
                p.test(toks, op["value"])
            elif name == "copy":
                p.copy(parse_pointer(op["from"]), toks)
            else:
                p.move(parse_pointer(op["from"]), toks)
            if name != "test":
                settle(was_open)
    except BaseException as exc:
        snap.restore()
        if isinstance(exc, E.Refusal) and exc.index is None:
            exc.index = i
        raise
    finally:
        doc.bounds = None
    return any(isinstance(op, dict) and op.get("op") != "test" for op in ops)


def apply_merge(
    doc: Doc, patch: Any, limits: Any, bounds: Any, settle: Callable[[bool], None]
) -> None:
    snap = Snapshot(doc)
    p = Patcher(doc, limits)
    doc.bounds = bounds
    try:
        p.merge(patch, settle)
    except BaseException:
        snap.restore()
        raise
    finally:
        doc.bounds = None
