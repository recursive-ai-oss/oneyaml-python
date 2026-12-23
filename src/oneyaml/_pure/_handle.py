"""The ``Handle`` of the pure backend: one parsed stream behind the backend interface.

Two kinds of token address a node. Calls that read or edit one place (``kind``, ``value``,
``set``, ...) take the tokens of a Python view: a ``str`` is a key that is that string (or, when
no string key fits, a key that is not a string and reads as that text), an ``int``, ``float``,
``bool`` or ``None`` is the key of exactly that value, a ``tuple`` or ``FrozenMapping`` is a
collection key, and an ``int`` or a string of digits is an index into a sequence. Pointers
(``pointer``, ``patch``, ``merge_patch``) are RFC 6901 text: a token is matched against the
text of the keys, and two keys with one text are ambiguous.
"""

from __future__ import annotations

import re
from bisect import bisect_right
from collections.abc import Callable
from functools import wraps
from threading import get_ident
from time import sleep
from typing import Any

from .._errors import PatchError, YAMLError, make_error
from .._limits import _NONE, Limits
from .._styles import styled
from .._types import FrozenMapping, Tagged, WideFloat
from . import _bounds as B
from . import _comments as C
from . import _construct, _prepare
from . import _edit as E
from . import _patch as P
from . import _tree as T
from . import _write as W
from ._parser import parse_events
from ._prepare import Prepared, restyle
from ._tree import K_ALIAS, K_MAP, K_SCALAR, K_SEQ, KIND_NAMES, Doc, Parsed

_STYLE = {":": "plain", "'": "single-quoted", '"': "double-quoted", "|": "literal", ">": "folded"}
_SURROGATE = re.compile("[\ud800-\udfff]").search
_TRAILING = re.compile(r"[ \t]*(#[^\r\n]*)").match
_TOKEN_TYPES = (str, int, float, bool, tuple, FrozenMapping, Tagged, type(None))


def _tokens(path: Any) -> list:
    """The tokens of ``path``, checked."""
    if isinstance(path, (str, bytes, bytearray)) or not hasattr(path, "__iter__"):
        raise TypeError(f"a path is a list of tokens, not {type(path).__name__}")
    out = list(path)
    for i, t in enumerate(out):
        if not isinstance(t, _TOKEN_TYPES):
            raise TypeError("a path token is a str, int, float, bool, None, tuple or FrozenMapping")
        # A subclass is read by its base value, without running any method of the caller's.
        if isinstance(t, str):
            out[i] = str.__str__(t)
        elif isinstance(t, int) and type(t) is not bool:
            out[i] = int.__add__(t, 0)
        elif isinstance(t, float) and type(t) is not WideFloat:
            out[i] = float.__mul__(t, 1.0)
    return out


def _in_use() -> YAMLError:
    return make_error(
        "the document is already in use by this thread (a call made from code that runs while "
        "the document is being edited)",
        "other",
    )


# How often a read is made again because the document was edited while it ran.
_TRIES = 8


def _settled(call: Callable[..., Any]) -> Callable[..., Any]:
    """Answer a read from one version of the text and its positions, though they are changed in
    place: a read that an edit ran into is made again.

    Code that runs during a read on the same thread (a finalizer, a signal handler) may edit;
    whether the path still names the same item is then for the caller, who watches the version.
    Other threads are kept out by the lock a ``Document`` holds; on a bare handle the read waits
    for their edits."""

    @wraps(call)
    def read(self: Any, *args: Any) -> Any:
        me = get_ident()
        tries = 0
        while True:
            begun = self._begun
            if self._busy and self._busy != me:
                sleep(0)
                continue
            seen = self._edits
            error = None
            try:
                result = call(self, *args)
            except Exception as exc:
                error = exc
            # Another thread's edit, finished or not, leaves nothing to trust.
            if self._begun != begun and self._writer != me:
                continue
            if seen == self._edits or self._editor != me:
                break
            tries += 1
            if tries == _TRIES:
                message = f"the document was edited during each of {_TRIES} tries to read"
                raise make_error(message, "other")
        if error is None:
            return result
        try:
            raise error
        finally:
            error = None  # it holds this frame through its traceback

    return read


def _refused(exc: E.Refusal) -> PatchError:
    """The error of a patch or pointer call."""
    return PatchError(exc.message, category=exc.category, index=exc.index)


def _fail(exc: E.Refusal) -> Exception:
    """An edit error of a view call: the plain library error with the edit's category."""
    return make_error(exc.message, exc.category or "other")


class Handle:
    """A lossless stream. Documents are addressed by index, nodes by a list of tokens."""

    __slots__ = ("_begun", "_busy", "_editor", "_edits", "_lines", "_p", "_writer", "stamp")

    def __init__(self, parsed: Parsed) -> None:
        self._p = parsed
        self.stamp = [0]  # the version, see ``version``
        # The thread whose edit is changing the rows and text, 0 for none. Code that runs
        # meanwhile on this thread (a finalizer, a key's ``__eq__``) is refused: it would see
        # half an edit, and what it wrote would be lost if the edit were rolled back.
        self._busy = 0
        self._begun = 0  # how many edits have started, and on which thread the last one did
        self._writer = 0
        self._edits = 0  # how often the text changed, and on which thread it last did
        self._editor = 0
        # The stream's text and where its lines start, kept while the documents' text is.
        self._lines: tuple[list[str], str, list[int]] | None = None

    # ---- identity -----------------------------------------------------------------------

    @property
    def encoding(self) -> str:
        return self._p.codec

    def version(self) -> int:
        """Bumps on every edit that can move or replace a collection."""
        return self.stamp[0]

    def _moved(self, since: int | None) -> bool:
        """Whether the version has moved past ``since``, the one a caller saw. A call that
        edits then does nothing and returns None."""
        return since is not None and since != self.stamp[0]

    def _begin(self) -> None:
        """Note that the rows and text are about to change."""
        self._busy = self._writer = get_ident()
        self._begun += 1

    def _changed(self, doc: Doc, before: str) -> None:
        """Note an edit that left other text than it found: rows found before it are gone."""
        if doc.text != before:
            self._edits += 1
            self._editor = get_ident()

    def count(self) -> int:
        return len(self._p.docs)

    def emit(self) -> bytes:
        self._free()
        p = self._p
        text = "".join([d.text for d in p.docs]) if p.docs else p.tail
        return p.bom + text.encode(p.codec, "surrogatepass")

    # ---- reads --------------------------------------------------------------------------

    def _free(self) -> None:
        if self._busy == get_ident():
            raise _in_use()

    def _doc(self, d: Any) -> Doc:
        if not isinstance(d, int) or isinstance(d, bool):
            raise TypeError("the document index must be an int")
        docs = self._p.docs
        if not 0 <= d < len(docs):
            raise IndexError(f"no document {d} in the stream")
        return docs[d]

    def _find(
        self, d: Any, path: Any, follow: bool = True, from_end: bool = False
    ) -> tuple[Doc, E.Loc]:
        toks = _tokens(path)
        doc = self._doc(d)
        if not doc.kind:
            raise KeyError("the document is empty")
        try:
            return doc, E.locate(doc, toks, True, follow, from_end)
        except E.ThroughAlias:
            raise make_error(
                "the path goes through an alias; edit the anchored node instead", "refused-alias"
            ) from None
        except E.Refusal as exc:
            raise _fail(exc) from None

    @_settled
    def kind(self, d: int, path: Any) -> str:
        self._free()
        doc, loc = self._find(d, path)
        return KIND_NAMES[doc.kind[T.follow(doc, loc.row)]]

    def value(self, d: int, path: Any, tally: list[int] | None = None) -> Any:
        """The plain data at ``path``. A call that reads every document passes the same
        ``tally`` each time (see ``value_of``); it is added to once, however often the read
        has to be made."""
        value, spent = self._value(d, path, tally)
        if tally is not None:
            tally[:] = spent
        return value

    @_settled
    def _value(self, d: int, path: Any, tally: list[int] | None) -> tuple[Any, list[int] | None]:
        self._free()
        doc, loc = self._find(d, path)
        tally = None if tally is None else list(tally)  # a read made again starts over
        if tally is not None and d == 0 and self._p.bom:
            tally[3] += 3  # the stream's bytes start with its byte order mark
        try:
            return T.value_of(doc, loc.row, self._p.limits, tally), tally
        except YAMLError as exc:
            if tally is None or not d or exc.line is None:
                raise
            # A call over the whole stream says where in the stream, not in the document.
            before = "".join(x.text for x in self._p.docs[:d])
            line = exc.line + before.count("\n") + before.count("\r") - before.count("\r\n")
            raise make_error(exc.message, exc.category, line, exc.column) from None

    @_settled
    def items(self, d: int, path: Any, indices: list[int]) -> tuple[list, list[int]]:
        """The items of a sequence at ``indices``, read as one: ``(values, collections)``.
        ``collections`` lists the places in ``values`` that hold a collection, left ``None``."""
        self._free()
        doc, loc = self._find(d, path)
        rows = T.children(doc, T.follow(doc, loc.row))
        chosen = [rows[i] for i in indices]
        nested = [p for p, r in enumerate(chosen) if doc.kind[T.follow(doc, r)] in (K_MAP, K_SEQ)]
        skip = set(nested)
        read = iter(
            T.values_of(doc, [r for p, r in enumerate(chosen) if p not in skip], self._p.limits)
        )
        return [None if p in skip else next(read) for p in range(len(chosen))], nested

    @_settled
    def read(self, d: int, path: Any) -> tuple[str, Any]:
        """``(kind, value)``: the value of a scalar, ``None`` for a collection (a view reads it
        by path). One walk where ``kind`` and ``value`` would make two."""
        self._free()
        doc, loc = self._find(d, path)
        k = doc.kind[T.follow(doc, loc.row)]
        if k in (K_MAP, K_SEQ):
            return KIND_NAMES[k], None
        return KIND_NAMES[k], T.value_of(doc, loc.row, self._p.limits)

    @_settled
    def length(self, d: int, path: Any) -> int:
        self._free()
        doc, loc = self._find(d, path)
        r = T.follow(doc, loc.row)
        if doc.kind[r] in (K_MAP, K_SEQ):
            return T.count_items(doc, r)
        raise TypeError("a scalar has no length")

    @_settled
    def keys(self, d: int, path: Any) -> list:
        """The keys of a mapping as Python values (collection keys frozen), in document order."""
        self._free()
        doc, loc = self._find(d, path)
        r = T.follow(doc, loc.row)
        if doc.kind[r] != K_MAP:
            raise TypeError("only a mapping has keys")
        digits = self._p.limits._native[8]
        cap = None if digits >= _NONE else digits
        try:
            charged = [0, 0]  # one alias budget for the whole list, as for one read
            limits = self._p.limits
            return [T.key_value(doc, k, cap, limits, charged) for k, _v in E.members(doc, r)]
        except T._Fail as exc:
            raise self._error(doc, exc) from None

    def _error(self, doc: Doc, exc: T._Fail) -> Exception:
        line, col = T.linecol(doc.text, exc.offset)
        return make_error(exc.message, exc.category, line, col, exc.offset)

    @_settled
    def info(self, d: int, path: Any) -> tuple:
        """``(style, tag, anchor, comments, line, column)`` of the node itself; ``comments``
        is ``(above, eol, below)``."""
        self._free()
        doc, loc = self._find(d, path)
        r = loc.row
        k = doc.kind[r]
        if k == K_ALIAS:
            style = "alias"
        elif k == K_SCALAR:
            style = _STYLE[doc.sty[r]]
        else:
            style = "block" if doc.sty[r] == "b" else "flow"
        tag = doc.tag[r] if k != K_ALIAS else None
        anchor = doc.anc[r] if k != K_ALIAS else None
        comment = _comments(doc, loc)
        pos = doc.ps[r] if k != K_ALIAS else doc.st[r]
        before = "".join([x.text for x in self._p.docs[:d]])
        line, col = T.linecol(before + doc.text, len(before) + pos)
        return style, tag, anchor, comment, line, col

    @_settled
    def locate(self, d: int, path: Any) -> tuple[int, int, int, int, tuple]:
        """``(line, column, end_line, end_column, (above, eol, below))`` of the node: 1-based,
        the end just after its last character. A negative integer counts a sequence from its
        end."""
        self._free()
        doc, loc = self._find(d, path, True, True)
        r = loc.row
        start = doc.ps[r] if doc.kind[r] != K_ALIAS else doc.st[r]
        end = doc.en[r]
        last = r + doc.sz[r] - 1
        if doc.kind[last] == K_SCALAR and doc.sty[last] in "|>":
            end = _block_scalar_end(doc.text, doc.st[last])
        before = "".join([x.text for x in self._p.docs[:d]])
        whole = before + doc.text
        line, col = T.linecol(whole, len(before) + start)
        end_line, end_col = T.linecol(whole, len(before) + end)
        return line, col, end_line, end_col, _comments(doc, loc)

    # ---- edits --------------------------------------------------------------------------

    def _edit(self, doc: Doc, work: Any) -> bool:
        """Run ``work`` on the document's rows; a failure leaves them as they were."""
        snap = P.Snapshot(doc)
        doc.bounds = B.Bounds.of(self._p)
        was_open = E.open_end(doc)
        try:
            done = work()
            self._seal(doc, was_open)
            return done
        except E.ThroughAlias:
            snap.restore()
            raise E.refuse(
                "refused-alias", "the path goes through an alias; edit the anchored node instead"
            ) from None
        except BaseException:
            snap.restore()
            raise
        finally:
            doc.bounds = None

    def prepare(self, value: Any) -> Prepared:
        """Convert a value ahead of an edit, so the caller can do it outside any lock."""
        if isinstance(value, Prepared):
            return value
        return _prepare.prepare(value, self._p.limits)

    def set(self, d: int, path: Any, value: Any, since: int | None = None) -> bool | None:
        """Make the node at ``path`` hold ``value`` (a missing mapping key is added). True when
        the edit could move or replace a collection (the version moved)."""
        self._free()  # before anything reads rows an edit may have half changed
        toks = _tokens(path)
        prepared = self.prepare(value)
        seen = self._edits
        if self._moved(since):
            return None
        doc = self._doc(d)

        def work(value: Any) -> bool:
            coll = W.is_collection(value.value if isinstance(value, Tagged) else value)
            if not toks:
                loc = E.Loc()
                was = doc.kind[T.follow(doc, 0)] in (K_MAP, K_SEQ)
                E.replace_value(doc, loc, value)
                return was or coll
            ploc = E.locate(doc, toks[:-1], True, False)
            pr = ploc.row
            last = toks[-1]
            if doc.kind[pr] == K_ALIAS:
                raise E.ThroughAlias
            if doc.kind[pr] == K_MAP:
                v, kr = T.find_entry(doc, pr, last)
                if v == -2:
                    raise E.refuse("refused-ambiguous", f"more than one key reads {last!r}")
                if v >= 0:
                    loc = E.locate(doc, toks, True, False)
                    was = doc.kind[T.follow(doc, v)] in (K_MAP, K_SEQ)
                    E.replace_value(doc, loc, value)
                    return was or coll
                if isinstance(last, str) and not last.isascii() and _SURROGATE(last):
                    raise KeyError(last)
                E.insert_member(doc, ploc, last, value, False)
                return False
            if doc.kind[pr] == K_SEQ:
                loc = E.locate(doc, toks, True, False)
                was = doc.kind[T.follow(doc, loc.row)] in (K_MAP, K_SEQ)
                E.replace_value(doc, loc, value)
                return was or coll
            raise KeyError(f"{last!r}: the node is a scalar, not a collection")

        if not doc.kind:
            raise KeyError("the document is empty")
        done = self._write(doc, prepared, work, since, seen)
        return None if done is _MOVED else bool(done)

    def _write(
        self,
        doc: Doc,
        prepared: Prepared | None,
        work: Callable[[Any], Any],
        since: int | None = None,
        seen: int | None = None,
    ) -> Any:
        """Run the edit ``work(value)``, all or nothing; a true result is one that moved the
        version on. ``seen`` is the count of edits from before the place was worked out: the
        rows it names are gone after another. With style hints the result is read
        again, and hints that would change what reads back are weakened: block scalars to double
        quotes, then no hints at all."""
        self._free()
        if self._moved(since) or (seen is not None and seen != self._edits):
            return _MOVED
        self._begin()
        before = doc.text
        try:
            value = None if prepared is None else prepared.value
            if prepared is None or not prepared.hinted:
                done = self._edit(doc, lambda: work(value))
                self.stamp[0] += bool(done)  # before any other code can run
                return done
            for weaker in (None, False, True):
                tried = value if weaker is None else restyle(value, weaker)
                snap = P.Snapshot(doc)
                done = self._edit(doc, lambda tried=tried: work(tried))
                fresh = _reread(doc.text, self._following(doc))
                if fresh is not None and C.same_data(doc, fresh):
                    self.stamp[0] += bool(done)
                    return done
                snap.restore()
            refusal = E.refuse("other", "the edit would not read back")
        except E.Refusal as exc:
            refusal = exc
        finally:
            self._busy = 0
            self._changed(doc, before)
        # The document is as it was: what building the error runs may edit it.
        raise _fail(refusal)

    def _seal(self, doc: Doc, was_open: bool) -> None:
        """Keep what follows the document out of it, after an edit.

        A block scalar at the end of the input is first made to read as it should (see
        ``keep_end``). An indented comment before the next ``---`` belongs to the next
        document's text, so nothing that looks at this document's alone sees it: a block scalar
        the edit left at the end would read it as content. That scalar is written double-quoted
        instead."""
        following = self._following(doc)
        E.keep_end(doc, was_open, not following)
        if not _INDENTED_COMMENT(following):
            return
        fresh = _reread(doc.text, following)
        if fresh is not None and C.same_data(doc, fresh):
            return
        if _ends_in_block_scalar(doc):
            _quote_end(doc)
            fresh = _reread(doc.text, following)
            if fresh is not None and C.same_data(doc, fresh):
                return
        raise E.refuse("other", "the edit would not read back")

    def _following(self, doc: Doc) -> str:
        """The text of the document after ``doc``, "" after the last one."""
        docs = self._p.docs
        at = next(i for i, other in enumerate(docs) if other is doc)
        return docs[at + 1].text if at + 1 < len(docs) else ""

    def insert(
        self, d: int, path: Any, index: int, value: Any, since: int | None = None
    ) -> bool | None:
        """Insert ``value`` before item ``index`` of the sequence at ``path``; an index past
        the end appends."""
        self._free()  # before anything reads rows an edit may have half changed
        prepared = self.prepare(value)
        seen = self._edits
        if self._moved(since):
            return None
        try:
            doc, loc = self._find(d, path, False)
            r = loc.row
            if doc.kind[r] == K_ALIAS:
                raise make_error(
                    "the path goes through an alias; edit the anchored node instead",
                    "refused-alias",
                )
            if doc.kind[r] != K_SEQ:
                raise TypeError("only a sequence takes insert")
            n = T.count_items(doc, r)
        except Exception:
            if seen != self._edits:
                return None  # what was refused was found in rows an edit has since changed
            raise
        shifts = index < n

        def work(value: Any) -> bool:
            E.insert_item(doc, loc, min(index, n), value)
            return shifts

        return None if self._write(doc, prepared, work, since, seen) is _MOVED else True

    def insert_entry(
        self,
        d: int,
        path: Any,
        index: int,
        key: Any,
        value: Any,
        since: int | None = None,
    ) -> bool | None:
        """Add ``key: value`` before entry ``index`` of the mapping at ``path``; an index past
        the end appends. A key the mapping already has is refused."""
        self._free()  # before anything reads rows an edit may have half changed
        prepared = self.prepare(value)
        key = _tokens([key])[0]
        if type(key) is str and not key.isascii() and _SURROGATE(key):
            raise make_error("the string holds a lone surrogate, which is not text", "encoding")
        seen = self._edits
        if self._moved(since):
            return None
        try:
            doc, loc = self._find(d, path, False)
            r = loc.row
            if doc.kind[r] == K_ALIAS:
                raise make_error(
                    "the path goes through an alias; edit the anchored node instead",
                    "refused-alias",
                )
            if doc.kind[r] != K_MAP:
                raise TypeError("only a mapping takes a key at a position")
            self._free()
            self._busy = get_ident()  # comparing keys can run the caller's code
            try:
                found = T.find_entry(doc, r, key)[0]
            finally:
                self._busy = 0
            if found != -1:
                raise YAMLError(
                    f"the mapping already has the key {key!r}", category="duplicate-key"
                )
        except Exception:
            if seen != self._edits:
                return None
            raise

        def work(value: Any) -> None:
            E.insert_entry(doc, loc, index, key, value)

        return None if self._write(doc, prepared, work, since, seen) is _MOVED else True

    # ---- the first entry of an empty document --------------------------------------------

    def fill(self, d: int, how: str, value: Any, since: int | None = None) -> bool | None:
        """Give document ``d``, which holds nothing but comments and markers, ``value`` as its
        content, after its comments: ``how`` is ``"set"`` or ``"merge_patch"``."""
        self._free()
        if self._moved(since):
            return None
        p = self._p
        if p.docs:
            head = "".join([x.text for x in p.docs[:d]])
            text = self._doc(d).text
            rest = "".join([x.text for x in p.docs[d + 1 :]])
        else:
            head, text, rest = "", p.tail, ""
        end = _END_MARKER(text) if p.docs else None
        at = len(text) if end is None else end.start()
        newline = "\r\n" if "\r\n" in text else "\n"
        lead = "" if not text[:at] or text[at - 1] in "\r\n" else newline
        text = text[:at] + lead + "null" + newline + text[at:]
        # Read and edited apart, so that nothing changes if the value is refused.
        twin = parse(p.bom + (head + text + rest).encode(p.codec), Limits.none())
        twin._p.limits = p.limits
        if how == "set":
            twin.set(d, [], value)
        else:
            twin.merge_patch(d, value)
        self._adopt(twin)
        return True

    def restore(self, data: bytes) -> None:
        """Go back to ``data``, the bytes this handle gave before some edits."""
        self._free()
        twin = parse(data, Limits.none())
        twin._p.limits = self._p.limits
        self._adopt(twin)

    def _adopt(self, twin: Handle) -> None:
        self._begin()
        try:
            self._p.docs, self._p.tail = twin._p.docs, twin._p.tail
            self._edits += 1
            self._editor = get_ident()
            self.stamp[0] += 1
        finally:
            self._busy = 0

    # ---- comments -----------------------------------------------------------------------

    def set_comment(
        self, d: int, path: Any, changes: dict, since: int | None = None
    ) -> bool | None:
        """Change the comments of the entry at ``path``. ``changes["above"]`` is a list of
        comment texts (empty: none), ``changes["eol"]`` a text or None; neither holds the ``#``.
        A key that is absent is left as it is. All or nothing."""
        self._free()  # before anything reads rows an edit may have half changed
        toks = _tokens(path)
        if not toks:
            raise TypeError("the root of a document has no entry to comment")
        seen = self._edits
        if self._moved(since):
            return None
        try:
            doc, loc = self._find(d, toks, False)
        except Exception:
            if seen != self._edits:
                return None
            raise
        self._free()
        if self._moved(since) or seen != self._edits:
            return None
        self._begin()
        snap = P.Snapshot(doc)
        before = doc.text
        bounds = B.Bounds.of(self._p)
        try:
            if "above" in changes:
                lines = [_raw_comment(t) for t in changes["above"]]
                start = C.entry_start(doc, loc)
                old = [at for at, _ in _leading_lines(doc, start)]
                loc = self._recomment(d, toks, doc, C.above_edit(doc, start, old, lines))
                if _leading(doc, C.entry_start(doc, loc)) != ("\n".join(lines) or None):
                    raise E.refuse("other", "the comment would belong to another node")
            if "eol" in changes:
                raw = None if changes["eol"] is None else _raw_comment(changes["eol"])
                old = sorted(at for at in _trailing_at(doc, loc) if at >= 0)
                text = C.eol_edit(doc, loc, C.entry_start(doc, loc), old, raw)
                loc = self._recomment(d, toks, doc, text)
                if _trailing(doc, loc) != raw:
                    raise E.refuse("other", "the comment would belong to another node")
            if bounds is not None and bounds.max_size < _NONE:
                bounds.resize(snap.text, doc.text)
        except E.Refusal as exc:
            snap.restore()
            refusal = exc
        except BaseException:
            snap.restore()
            raise
        else:
            return True
        finally:
            self._busy = 0
            self._changed(doc, before)
        if refusal.category == "other":  # no place for the comment
            raise make_error(refusal.message, "refused-comment")
        raise _fail(refusal)

    def _recomment(self, d: int, toks: list, doc: Doc, text: str) -> E.Loc:
        fresh = _reread(text)
        if fresh is None or not C.same_data(doc, fresh):
            raise E.refuse("other", "the comment would change what the document reads")
        C.adopt(doc, fresh)
        return self._find(d, toks, False)[1]

    def leading_comment(self, d: int, path: Any) -> str | None:
        """The comment lines above the entry at ``path``, as written."""
        self._free()
        doc, loc = self._find(d, path, False)
        return _leading(doc, C.entry_start(doc, loc))

    def marks(self, d: int, path: Any) -> tuple[int, int, list]:
        """``(line, column, entries)`` of the collection at ``path``, 1-based; each entry is
        ``(key line, key column, line, column)``, the key's pair None in a sequence."""
        self._free()
        doc, loc = self._find(d, path)
        r = T.follow(doc, loc.row)
        if doc.kind[r] == K_MAP:
            pairs = E.members(doc, r)
        elif doc.kind[r] == K_SEQ:
            pairs = [(-1, c) for c in E.items(doc, r)]
        else:
            raise TypeError("a scalar has no entries")
        place = self._placer(d)

        def at(i: int) -> tuple[int, int]:
            return place(doc.ps[T.follow(doc, i)])  # an alias is where what it stands for is

        out = [((None, None) if k < 0 else at(k)) + at(v) for k, v in pairs]
        return (*at(r), out)

    def _placer(self, d: int) -> Callable[[int], tuple[int, int]]:
        texts = [x.text for x in self._p.docs]
        cached = self._lines
        if cached is None or len(cached[0]) != len(texts) or any(map(_differ, cached[0], texts)):
            whole = "".join(texts)
            starts = [0, *(m.end() for m in _BREAK.finditer(whole))]
            cached = self._lines = (texts, whole, starts)
        _, whole, starts = cached
        base = sum(map(len, texts[:d]))

        def place(pos: int) -> tuple[int, int]:
            pos += base
            line = bisect_right(starts, pos)
            a = starts[line - 1]
            return line, T.linecol(whole[a:pos], pos - a)[1]

        return place

    def remove(self, d: int, path: Any, since: int | None = None) -> bool | None:
        self._free()  # before anything reads rows an edit may have half changed
        toks = _tokens(path)
        if not toks:
            self._doc(d)
            raise TypeError("the root of a document cannot be removed")
        seen = self._edits
        if self._moved(since):
            return None
        try:
            doc, parent = self._find(d, toks[:-1], False)
            if doc.kind[parent.row] == K_ALIAS:
                raise make_error(
                    "the path goes through an alias; edit the anchored node instead",
                    "refused-alias",
                )
            doc, loc = self._find(d, toks, False)
        except Exception:
            if seen != self._edits:
                return None
            raise

        def work(_: Any) -> bool:
            E.remove_node(doc, loc)
            return True

        return None if self._write(doc, None, work, since, seen) is _MOVED else True

    # ---- patches ------------------------------------------------------------------------

    def _patch_doc_or_refuse(self, d: Any) -> Doc:
        try:
            return self._patch_doc(d)
        except E.Refusal as exc:
            refusal = exc
        raise _refused(refusal)

    def _patch_doc(self, d: Any) -> Doc:
        if not isinstance(d, int) or isinstance(d, bool):
            raise TypeError("the document index must be an int")
        docs = self._p.docs
        if not 0 <= d < len(docs):
            raise E.refuse("patch-path", f"the stream has no document {d}")
        return docs[d]

    @_settled
    def resolve(self, d: int, pointer: str) -> list:
        """The exact tokens an RFC 6901 pointer leads through (see ``_resolve``)."""
        self._free()
        try:
            return self._resolve(d, pointer)
        except E.Refusal as exc:
            refusal = exc
        raise _refused(refusal)

    def _resolve(self, d: int, pointer: str) -> list:
        """The exact tokens an RFC 6901 pointer leads through, keys read by their text (so the
        tokens name the keys themselves: ``/1`` on ``0x1: a`` gives ``[1]``). A malformed pointer
        or two keys that fit is a ``PatchError``; nothing there is a ``KeyError`` or
        ``IndexError``."""
        if not isinstance(pointer, str):
            raise TypeError("a pointer is a str")
        toks = P.parse_pointer(pointer)
        doc = self._doc(d)
        if not doc.kind:
            if toks:
                raise KeyError("the document is empty")
            return []
        out: list = []
        row = 0
        kind = doc.kind
        for tok in toks:
            row = T.follow(doc, row)
            k = kind[row]
            if k == K_MAP:
                v, kr = T.find_member(doc, row, tok)
                if v == -2:
                    raise E.refuse("refused-ambiguous", f"more than one key reads {tok!r}")
                if v == -1:
                    raise KeyError(tok)
                try:
                    out.append(T.key_value(doc, kr, None, self._p.limits))
                except T._Fail as exc:
                    raise self._error(doc, exc) from None
                row = v
            elif k == K_SEQ:
                i = E.parse_index(tok)
                if i < 0:
                    if E.is_index_text(tok):
                        raise IndexError(f"index {tok} is out of range")
                    raise KeyError(tok)
                c, _pe = E.item_at(doc, row, i)
                if c < 0:
                    raise IndexError(f"index {i} is out of range")
                out.append(str(i))
                row = c
            else:
                raise KeyError(f"{tok}: the node is a scalar, not a collection")
        return out

    def _ops(self, ops: Any) -> list:
        try:
            return self._read_ops(ops)
        except E.Refusal as exc:
            refusal = exc
        raise _refused(refusal)

    def _read_ops(self, ops: Any) -> list:
        """The operations of a patch given as text (read under the document's limits) or as
        data (converted)."""
        limits = self._p.limits
        if isinstance(ops, str):
            try:
                ops = _construct.load(ops, limits, False)
            except YAMLError as exc:
                if exc.category == "limit":
                    raise E.refuse("limit", exc.message) from None
                raise E.refuse(
                    "patch-invalid", f"the patch is not valid JSON: {exc.message}"
                ) from None
        else:
            ops = _unhinted(self.prepare(ops))
        if not isinstance(ops, list):
            raise E.refuse("patch-invalid", "a patch is an array of operations")
        return ops

    def patch(self, d: int, ops: Any) -> None:
        """Apply an RFC 6902 patch (a list of operations, or JSON text), all or nothing."""
        self._free()  # before anything reads rows an edit may have half changed
        ops = self._ops(ops)
        doc = self._patch_doc_or_refuse(d)
        settle = self._settler(doc)
        self._apply(
            doc, lambda: P.apply_patch(doc, ops, self._p.limits, B.Bounds.of(self._p), settle)
        )

    def _settler(self, doc: Doc) -> Callable[[bool], None]:
        """What leaves the end of ``doc`` after one operation of a patch as that operation alone
        would, so that a patch writes the bytes of its operations made one after the other."""
        following = self._following(doc)
        comment = _INDENTED_COMMENT(following)
        indent = len(comment[1]) if comment else 0

        def settle(was_open: bool) -> None:
            E.keep_end(doc, was_open, not following)
            if indent:
                _quote_swallowing_end(doc, indent)

        return settle

    def merge_patch(self, d: int, patch: Any) -> None:
        """Apply an RFC 7396 merge patch (a JSON-shaped value), all or nothing."""
        self._free()  # before anything reads rows an edit may have half changed
        patch = _unhinted(self.prepare(patch))
        doc = self._patch_doc_or_refuse(d)
        settle = self._settler(doc)

        def merge() -> bool:
            P.apply_merge(doc, patch, self._p.limits, B.Bounds.of(self._p), settle)
            return True

        self._apply(doc, merge)

    def _apply(self, doc: Doc, work: Callable[[], bool]) -> None:
        """Run a patch that rolls itself back when it fails."""
        self._free()
        self._begin()
        snap = P.Snapshot(doc)
        before = doc.text
        was_open = E.open_end(doc)
        try:
            if work():
                doc.bounds = B.Bounds.of(self._p)
                try:
                    self._seal(doc, was_open)
                except BaseException:
                    snap.restore()
                    raise
                finally:
                    doc.bounds = None
                self.stamp[0] += 1
            return
        except E.Refusal as exc:
            refusal = exc
        finally:
            self._busy = 0
            self._changed(doc, before)
        raise _refused(refusal)


# A comment that is indented, on the first line that is not blank; the group is its indentation.
_INDENTED_COMMENT = re.compile(r"(?:[ \t]*(?:\r\n|\r|\n))*([ \t]+)#").match


def _ends_in_block_scalar(doc: Doc) -> bool:
    return bool(doc.kind) and doc.kind[-1] == K_SCALAR and doc.sty[-1] in "|>"


def _quote_end(doc: Doc) -> None:
    """Write the block scalar that ends the document double-quoted."""
    value: Any = styled(doc.val[-1], '"')
    tag = doc.tag[-1]
    if tag is not None and not E.tag_survives(tag, value):
        value = Tagged(tag, value)
    E.replace_value(doc, _last_node(doc), value)


def _quote_swallowing_end(doc: Doc, indent: int) -> None:
    """Quote a block scalar at the end of the document that would read a comment indented by
    ``indent`` in the text that follows as content. Looks only at that scalar, so a patch can
    afford it after every operation."""
    if _ends_in_block_scalar(doc):
        content = E.block_content_indent(doc, len(doc.kind) - 1)
        if content is not None and indent >= content:
            _quote_end(doc)


def _last_node(doc: Doc) -> E.Loc:
    """Where the last node of the document is."""
    loc = E.Loc()
    row = 0
    while doc.kind[row] in (K_MAP, K_SEQ):
        child, before, count = row + 1, -1, 1
        while child + doc.sz[child] < row + doc.sz[row]:
            before, child, count = child, child + doc.sz[child], count + 1
        loc.anc.append(row)
        loc.parent = row
        if doc.kind[row] == K_MAP:
            loc.key, loc.index = before, -1
        else:
            loc.key, loc.index = -1, count - 1
            loc.prev_end = E.item_at(doc, row, count - 1)[1]
        row = child
    loc.row = row
    return loc


# What ``_write`` says when the stream was edited after ``since``.
_MOVED = object()


_PROPS_TRAILING = re.compile(r"[ \t]*(?:[&!][^ \t\r\n]*[ \t]*)*(#[^\r\n]*)").match
_COMMA_TRAILING = re.compile(r"[ \t]*,?[ \t]*(#[^\r\n]*)").match
_MARKER_LINE = re.compile(r"---(?:[ \t]|$)")
_QUESTION_LINE = re.compile(r"[ \t]*(?:[-?:][ \t]+)*\?[ \t]*(#[^\r\n]*)?\r?\n?$").match
_MARKER_END = re.compile(r"\.\.\.(?:[ \t]|$)").match
_DIRECTIVE_COMMENT = re.compile(r"(?:^|[ \t])(#.*)$")


def _comments(doc: Doc, loc: E.Loc) -> tuple[str | None, str | None, str | None]:
    """``(above, eol, below)``, the comments the node owns as the parsing engine attaches them:
    the comment lines above it, the comments that follow it on its line (and those between an
    entry's key, colon and value), and the indented lines right after a block entry.

    A mapping entry's comments belong to the entry, so its value reads them, then the ones
    above its own value when that starts a line. A block collection at the root starts with its
    first entry, which owns the comments directly above it; the root reads the document's
    header instead: the comments before ``---`` or among the directives, and those followed by
    a blank line before the content."""
    r = loc.row
    k = doc.kind[r]
    root = loc.parent < 0 and loc.key < 0
    block = k in (K_MAP, K_SEQ) and doc.sty[r] == "b"
    if loc.key >= 0 and loc.parent == 0 and _headed_key(doc):
        return None, _trailing(doc, loc), None  # above the empty key is the document's header
    above = eol = below = None
    if not (block and root):
        eol = _trailing(doc, loc)
        start = (
            E.entry_start(doc, loc.key)
            if loc.key >= 0
            else doc.ps[r]
            if k != K_ALIAS
            else doc.st[r]
        )
        if (
            loc.parent >= 0
            and loc.key < 0
            and doc.kind[loc.parent] == K_SEQ
            and (doc.sty[loc.parent] == "b" or loc.index > 0)
        ):
            start = E.dash_of(doc, loc.parent, loc.index, loc.prev_end)
        above = _leading(doc, start)
        if above is None and loc.key >= 0:
            above = _value_leading(doc, loc, block)
        below = _indented_after(doc, loc)
    if above is None and root:
        above = _header(doc, r)
    return above, eol, below


def _headed_key(doc: Doc) -> bool:
    """True when the document is a block mapping whose first key is empty and written as a bare
    ``:``; the engine reads the comments above that as the document's header."""
    return (
        bool(doc.kind)
        and doc.kind[0] == K_MAP
        and doc.sty[0] == "b"
        and len(doc.kind) > 1
        and doc.st[1] == doc.en[1]
        and doc.ps[1] == doc.st[1]
        and doc.text[doc.st[1] : doc.st[1] + 1] == ":"
    )


def _trailing(doc: Doc, loc: E.Loc) -> str | None:
    """The comments that follow the node, or its entry's parts, on their lines, in text order."""
    found = _trailing_at(doc, loc)
    return "\n".join(found[at] for at in sorted(found)) if found else None


def _trailing_at(doc: Doc, loc: E.Loc) -> dict[int, str]:
    """Those comments by their offset (negative for the one above a key, under its ``?``)."""
    r = loc.row
    k = doc.kind[r]
    text = doc.text
    found: dict[int, str] = {}

    def take(m: Any) -> None:
        if m:
            found[m.start(1)] = m.group(1)

    flow_parent = loc.parent >= 0 and doc.sty[loc.parent] in "fp"
    after = _COMMA_TRAILING if flow_parent else _TRAILING
    indicator = -1
    if loc.key >= 0:
        kr = loc.key
        start = E.entry_start(doc, kr)
        if text[start] == "?":
            take(_TRAILING(text, start + 1))
        elif E.only_blanks_before(text, start) and start > 0:
            # A key that starts its own line under a ``?`` whose line ends in a comment.
            above = text[E.prev_line(text, E.line_start(text, start)) : E.line_start(text, start)]
            m = _QUESTION_LINE(above)
            if m and m.group(1):
                found[-1 - start] = m.group(1)
        take(_TRAILING(text, doc.en[kr]))
        indicator = E.colon_after(doc, kr)
    elif loc.parent >= 0 and doc.kind[loc.parent] == K_SEQ and doc.sty[loc.parent] == "b":
        indicator = E.dash_of(doc, loc.parent, loc.index, loc.prev_end)
    if indicator >= 0:
        m = _PROPS_TRAILING(text, indicator + 1)
        if m and (k == K_ALIAS or doc.ps[r] >= m.start(1) or doc.st[r] == doc.en[r]):
            take(m)
    if k != K_ALIAS and doc.ps[r] < doc.st[r]:
        m = _PROPS_TRAILING(text, doc.ps[r])
        if m and m.start(1) < doc.st[r]:
            take(m)
    if k == K_SCALAR and doc.sty[r] in "|>":
        h = E._HEADER(text, doc.st[r])
        take(_TRAILING(text, h.end() if h else doc.st[r] + 1))
    elif k == K_ALIAS or (k == K_SCALAR and doc.st[r] != doc.en[r]):
        take(after(text, doc.en[r]))
    elif k in (K_MAP, K_SEQ) and doc.sty[r] in "fp":
        take(_TRAILING(text, doc.st[r] + 1))
        take(after(text, doc.en[r]))
    return found


def _value_leading(doc: Doc, loc: E.Loc, block: bool) -> str | None:
    """The comment lines the engine attaches to an entry's value itself: above a value that
    starts its own line, or above the ``:`` of an explicit entry."""
    r = loc.row
    text = doc.text
    colon = E.colon_after(doc, loc.key)
    if colon >= 0 and E.only_blanks_before(text, colon):
        got = _leading(doc, colon)
        if got is not None:
            return got
    k = doc.kind[r]
    has_props = k != K_ALIAS and doc.ps[r] < doc.st[r]
    start = doc.ps[r] if k != K_ALIAS else doc.st[r]
    if doc.st[r] == doc.en[r] and not has_props and k != K_ALIAS:
        return None  # an empty value has no place of its own
    if block and not has_props:
        return None  # a block collection starts with its first entry, which owns them
    if start > colon >= 0 and E.only_blanks_before(text, start):
        return _leading(doc, start)
    return None


_BLOCK_HEADER = re.compile(r"[|>](?:[1-9][+-]?|[+-][1-9]?)?").match


def _block_parent_indent(text: str, at: int) -> int:
    """The indentation of the block that holds the block scalar whose indicator is at ``at``: the
    column of the mapping key or of the ``-`` it follows, -1 at the top of a document. Read from
    the header line, which is all it takes."""
    ls = E.line_start(text, at)
    if ls == 0 and text.startswith("\ufeff"):
        ls = 1
    line = text[ls:at]
    if line.startswith("---") and (len(line) == 3 or line[3] in " \t"):
        return -1
    p = 0
    last = -1
    n = len(line)
    while True:
        while p < n and line[p] == " ":
            p += 1
        if p < n and line[p] in "-?:" and (p + 1 == n or line[p + 1] in " \t"):
            last = p
            p += 1
            continue
        break
    # Only properties between the indicators and the scalar: the scalar is the item itself.
    if all(t[0] in "&!" for t in line[p:].split()):
        return last
    return p


def _block_scalar_end(text: str, at: int) -> int:
    """Where a block scalar ends: just after its last content character. The spaces that make
    up the indentation of a trailing line, and the line breaks, are not content; the header is
    the end when the scalar has no content. ``at`` is the position of its indicator."""
    m = _BLOCK_HEADER(text, at)
    header_end = m.end() if m else at + 1
    digit = next((c for c in (m.group() if m else "") if c.isdigit()), None)
    n = len(text)
    first_line = E.line_end(text, header_end)
    if first_line >= n:
        return header_end
    body = E.next_line(text, first_line)
    parent = _block_parent_indent(text, at)
    if digit:
        indent = parent + int(digit)
    else:
        indent = -1
        j = body
        while j < n:
            e = E.line_end(text, j)
            seg = text[j:e]
            if seg.strip(" "):
                indent = len(seg) - len(seg.lstrip(" "))
                break
            if e >= n:
                break
            j = E.next_line(text, e)
        if indent <= parent:
            return header_end
    indent = max(indent, 0)
    pad = " " * indent
    last = None
    j = body
    while j < n:
        e = E.line_end(text, j)
        seg = text[j:e]
        if indent == 0 and seg.startswith(("---", "...")) and (len(seg) == 3 or seg[3] in " \t"):
            break
        if seg.strip(" ") and not seg.startswith(pad):
            break
        if len(seg) > indent:
            last = e
        if e >= n:
            break
        j = E.next_line(text, e)
    return header_end if last is None else last


def _closing_column(doc: Doc, start: int) -> int:
    """The column of the innermost block collection that ends just before ``start`` (the one
    holding the last content there), or -1."""
    last = -1
    for e in doc.en:
        if last < e <= start:
            last = e
    if last <= 0:
        return -1
    best = -1
    for r, k in enumerate(doc.kind):
        if k in (K_MAP, K_SEQ) and doc.sty[r] == "b" and doc.st[r] <= last - 1 < doc.en[r]:
            best = r  # rows come in document order, so a later match is a deeper one
    return E.col(doc.text, doc.st[best]) if best >= 0 else -1


def _leading(doc: Doc, start: int) -> str | None:
    lines = _leading_lines(doc, start)
    return "\n".join(line for _, line in lines) if lines else None


def _leading_lines(doc: Doc, start: int) -> list[tuple[int, str]]:
    """The comment lines directly above the node that starts at ``start``, blank lines between
    comments allowed. A comment directly after the entry before and indented more than it stays
    with that entry; after a blank line, one indented deeper than the node, below a deeper block
    that ends here, closes that block instead. Where the node is the first thing in the document,
    a blank line ends the comments (what is above it is the document header)."""
    text = doc.text
    if not E.only_blanks_before(text, start):
        return []
    column = E.col(text, start)
    # Lines inside a block scalar are its content, whatever they look like.
    inside = max(
        (
            doc.en[x]
            for x in range(len(doc.kind))
            if doc.kind[x] == K_SCALAR and doc.sty[x] in "|>" and doc.en[x] <= start
        ),
        default=-1,
    )
    # comment, its indent, a blank line below it, where its line starts
    found: list[tuple[str, int, bool, int]] = []
    a = E.line_start(text, start)
    gap = False
    top = False
    follows = False  # an entry at this level, or deeper, ends right above
    while True:
        if a <= 0:
            top = True
            break
        pls = E.prev_line(text, a)
        if pls < inside:
            follows = True
            break
        raw = text[pls:a]
        line = raw.strip(" \t\r\n\ufeff")
        if not line:
            gap = True
        elif line.startswith("#"):
            found.append((line, len(raw) - len(raw.lstrip(" \t")), gap, pls))
        else:
            top = line == "---" or line.startswith(("--- ", "---\t", "%"))
            follows = not top and len(raw) - len(raw.lstrip(" \t-?\ufeff")) >= column
            break
        a = pls
    if follows and found:
        above = text[E.prev_line(text, found[-1][3]) : found[-1][3]]
        if above.strip(" \t\r\n"):
            while found and found[-1][1] > column:
                if found.pop()[2]:
                    break  # a blank line: what is below it does not follow the entry
    closing = None
    lines = []
    for line, indent, gap_below, at in found:
        if indent > column and not top:
            if closing is None:
                closing = _closing_column(doc, start)
            if closing > column:
                break
        lines.append((at, line, gap_below))
    if top:
        lines = [x for x in lines if not x[2]]
    return [(at, line) for at, line, _ in reversed(lines)]


def _indented_after(doc: Doc, loc: E.Loc) -> str | None:
    """The comment lines directly after a block entry that are indented more than its key or
    its ``-``. Those after a block collection are its footer, which no call reads."""
    r = loc.row
    block = doc.kind[r] in (K_MAP, K_SEQ) and doc.sty[r] == "b"
    if block or loc.parent < 0 or doc.sty[loc.parent] != "b":
        return None
    text = doc.text
    column = E.col(text, C.entry_start(doc, loc))
    end = doc.en[r]
    if not (end > 0 and text[end - 1] in "\r\n"):
        end = E.next_line(text, E.line_end(text, end))
    lines = []
    while end < len(text):
        raw = text[end : E.line_end(text, end)]
        line = raw.lstrip(" \t")
        indent = len(raw) - len(line)
        if not line.startswith("#") or indent <= column:
            break
        lines.append(line.rstrip(" \t"))
        end = E.next_line(text, E.line_end(text, end))
    # Every comment between a document's last entry and the next "---" heads that document.
    while end < len(text):
        line = text[end : E.line_end(text, end)].strip(" \t")
        if line and not line.startswith("#"):
            if line == "---" or line.startswith(("--- ", "---\t")):
                return None
            break
        end = E.next_line(text, E.line_end(text, end))
    return "\n".join(lines) or None


def _header(doc: Doc, r: int) -> str | None:
    """The document header: comments before ``---`` or among the directives (a comment on a
    directive's line too), a comment on the ``---`` line, and the comments above the content that
    have a blank line after them. A document with no content has every comment of its own as
    header."""
    text = doc.text
    start = doc.ps[r] if doc.kind[r] != K_ALIAS else doc.st[r]
    empty = doc.kind[r] == K_SCALAR and doc.st[r] == doc.en[r] == start
    headed = r == 0 and _headed_key(doc)
    head = text if empty else text[:start]
    rows = re.split(r"\r\n|\r|\n", head.lstrip("\ufeff"))
    if not empty:
        # What precedes the content on its own line is not a line of the header, unless it is
        # the ``---`` the content follows.
        last = rows.pop().strip(" \t")
        if _MARKER_LINE.match(last + " "):
            rows.append(last)
    out: list[str] = []
    pending: list[str] = []  # comments after the marker, kept if a blank line follows them
    for raw in rows:
        line = raw.strip(" \t")
        if line.startswith("#"):
            pending.append(line)
        elif _MARKER_LINE.match(line + " "):
            out += pending
            pending = []
            m = _TRAILING(line, 3)
            if m:
                out.append(m.group(1))
        elif not line or (not empty and _MARKER_END(line + " ")):
            out += pending
            pending = []
        elif line.startswith("%"):  # a directive
            out += pending
            pending = []
            m = _DIRECTIVE_COMMENT.search(line)
            if m:
                out.append(m.group(1))
        elif empty and line.startswith("..."):
            break
        else:
            pending = []
    if empty or headed:
        out += pending
    return "\n".join(out) if out else None


_BREAK = re.compile(r"\r\n|\r|\n")


def _differ(a: str, b: str) -> bool:
    return a is not b


def _raw_comment(text: str) -> str:
    return "# " + text if text else "#"


def _unhinted(prepared: Prepared) -> Any:
    """A patch writes values its own way: style hints are dropped."""
    return restyle(prepared.value, True) if prepared.hinted else prepared.value


def _reread(text: str, following: str = "") -> Doc | None:
    """One document's text read again as it stands in the stream, before ``following``; None
    when it is not one well-formed document that ends where it did. (A block scalar written
    before an indented comment that the next document holds would take the comment in.)"""
    stream = text + following
    try:
        docs, _tail = T.build(stream, parse_events(stream, 1 << 62))
    except YAMLError:
        return None
    return docs[0] if docs and docs[0].text == text else None


# The marker that ends a document, on its own line.
_END_MARKER = re.compile(r"(?m)^\.\.\.(?=[ \t\r\n]|\Z)").search


def parse(data: Any, limits: Any) -> Handle:
    """Parse ``data`` into a lossless ``Handle`` (raises ``YAMLError``)."""
    return Handle(T.parse_stream(data, limits))
