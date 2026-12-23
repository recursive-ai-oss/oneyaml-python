"""Lossless documents: read a file, change one value, write it back, and only that value moves.

``parse`` returns a :class:`Document` over the active backend's handle. Collections read from it
are live views (:class:`MappingView`, :class:`SequenceView`); scalars read as plain Python
values. Views hold no data: each is a path from the document root, resolved on every use, so
they never show anything but the current text. An edit that removes or replaces a node, or
moves the items of a sequence, makes the views it strands raise :class:`StaleViewError` instead
of quietly addressing whatever is there now.
"""

from __future__ import annotations

import enum
import operator
import re
import sys
import threading
from collections.abc import (
    Callable,
    ItemsView,
    Iterable,
    Iterator,
    KeysView,
    Mapping,
    MutableMapping,
    MutableSequence,
    Sequence,
    ValuesView,
)
from dataclasses import dataclass
from operator import index
from typing import TYPE_CHECKING, Any, NamedTuple, overload

from . import _api, _styles
from ._convert import plain_of
from ._errors import EditError, LimitError, PatchError, YAMLError
from ._json import read_json
from ._limits import Limits
from ._protocols import SupportsWrite
from ._types import FrozenMapping, Tagged, plain_key

__all__ = [
    "Document",
    "Location",
    "MappingView",
    "Position",
    "SequenceView",
    "StaleViewError",
    "parse",
]


class StaleViewError(EditError):
    """A view was used after an edit removed or replaced the node it stood for."""

    def __init__(self, message: str = "the node this view stood for was removed or replaced"):
        super().__init__(message, category="stale-view")


class Position(NamedTuple):
    """Where a node starts: 1-based line and column (columns count characters)."""

    line: int
    column: int


@dataclass(frozen=True, kw_only=True, slots=True)
class Location:
    """Where a node is in the text, as :meth:`Document.locate` reports it.

    ``line`` and ``column`` are where the node starts, 1-based and counted in characters like
    the position of a :class:`YAMLError`; ``end_line`` and ``end_column`` are the place just
    after its last character. ``above``, ``eol`` and ``below`` are the node's comments, as
    the properties of the same names on a view read them (a scalar value is plain data, so
    this is where its comments are read)."""

    line: int
    column: int
    end_line: int
    end_column: int
    above: str | None = None
    eol: str | None = None
    below: str | None = None


# Shifts of one sequence kept apart before they are folded into a single stamp, and paths
# remembered before the books are cleared (views older than that count as stale).
_SHIFTS_KEPT = 64
_BOOKS_MAX = 100_000


def _norm(token: Any) -> str:
    """A token as text, so that a view built from a pointer compares with one built from keys."""
    if isinstance(token, str):
        return token
    if token is None:
        return "null"
    if isinstance(token, bool):
        return "true" if token else "false"
    return str(token)


# Types whose values are read without running any code of the caller's.
_PLAIN = frozenset({str, int, float, bool, type(None)})

_KIDS = dict  # the map type of the books' tree (a test swaps in one that counts lookups)


class _Book:
    """What edits did at one path: the node there was removed or replaced (``dead``), or the
    items of the sequence there moved (``moves``, ``floor``). Children are the paths below."""

    __slots__ = ("dead", "floor", "kids", "moves")

    def __init__(self) -> None:
        self.dead = 0
        self.floor = 0
        self.moves: list[tuple[int, int]] | None = None
        self.kids: dict[str, _Book] = _KIDS()


class _Core:
    """What every view of one stream shares: the backend handle and what edits did to paths.

    An edit that removes or replaces the node at a path stamps that path in a tree of books
    (one per document); one that moves the items of a sequence from an index on stamps the
    sequence. A view asks about the books along its own path in one pass down the tree, so a
    check costs the depth of the view and never the number of edits made since the view was
    taken, and stops at the first path nothing was ever recorded under.
    """

    __slots__ = ("books", "floor", "h", "limits", "lock", "nbooks", "tick", "stamp", "version")

    def __init__(self, handle: Any, limits: Limits) -> None:
        self.h = handle
        self.limits = limits
        # The handle keeps its version here too, to be looked at without a call.
        self.stamp = handle.stamp
        self.version = self.stamp[0]  # the one the books account for
        # Held across "is this view still good?" + the backend call + the note of an edit, so
        # that another thread's insert cannot slip in between and move the item under a view.
        # No user code ever runs under it: values are converted before it is taken.
        self.lock = threading.RLock()
        self.tick = 0
        self.books: dict[int, _Book] = {}
        self.nbooks = 0
        # Views older than this are all treated as stale (the books were cleared).
        self.floor = 0

    def record(self, d: int, path: tuple, index: int | None = None) -> None:
        """Note an edit: the node at ``path`` is gone (``index`` None), or the items of the
        sequence at ``path`` from ``index`` on moved."""
        self.tick += 1
        self.version = self.stamp[0]
        book = self.books.get(d)
        if book is None:
            book = self.books[d] = _Book()
            self.nbooks += 1
        for step in path:
            name = _norm(step)
            kid = book.kids.get(name)
            if kid is None:
                kid = book.kids[name] = _Book()
                self.nbooks += 1
            book = kid
        if index is None:
            book.dead = self.tick
        else:
            if book.moves is None:
                book.moves = []
            book.moves.append((self.tick, index))
            if len(book.moves) > _SHIFTS_KEPT:
                book.floor = self.tick
                book.moves.clear()
        if self.nbooks > _BOOKS_MAX:
            self._clear()
            self.floor = self.tick

    def _clear(self) -> None:
        self.books.clear()
        self.nbooks = 0

    def invalidate(self) -> None:
        """Every view taken so far is stale: a patch changed the document in ways not tracked
        edit by edit. A document's root is not a view of a node and stays good."""
        self.tick += 1
        self.version = self.stamp[0]
        self._clear()
        self.floor = self.tick

    def stale(self, d: int, path: tuple, tick: int) -> bool:
        if tick < self.floor and path:
            return True
        book = self.books.get(d)
        last = len(path)
        i = 0
        while book is not None:
            if book.dead > tick:
                return True
            if i == last:
                return False
            step = _norm(path[i])
            if book.floor > tick:
                return True
            moves = book.moves
            if moves and step.isdigit():
                at = int(step)
                if any(t > tick and index <= at for t, index in moves):
                    return True
            book = book.kids.get(step)
            i += 1
        return False


# ---- edits the native engine does not make yet ------------------------------------------------


# Mapping keys the engine cannot insert at a position.
_PURE_KEYS = (tuple, FrozenMapping, Tagged)


def _prepared(core: _Core, value: Any, pure: bool = False) -> Any:
    """``value`` as an edit takes it, converted before the stream lock is taken: reading it may
    run any code of the caller's (a lazy sequence, say), which must never run while another
    thread waits for that lock. ``pure``: the edit is made by the pure editor whatever the
    value holds."""
    if type(value) in _PLAIN:
        return value  # a plain scalar runs no code of the caller's to read
    if isinstance(value, _Node):
        value = plain_of(value, _Node)
    if not (pure and hasattr(core.h, "reload")):
        try:
            return core.h.prepare(value)
        except TypeError as exc:
            if not _styles.refused_wrapper(exc):
                raise
    # The native converter knows no style wrappers: the pure one reads them.
    from ._pure._prepare import prepare

    prepared = prepare(value, core.limits)
    if not pure and prepared.hinted and hasattr(core.h, "reload"):
        rules = _styles.style_rules(prepared.value)
        if rules is not None and _within_size(core, prepared.value):
            return core.h.prepare(prepared.value, rules)
    return prepared


def _steady(core: _Core, read: Callable[[], Any]) -> Any:
    """``read()``, the check of a view and the backend call it allows, with no edit between
    them that moved anything; call it with the stream lock held. The lock lets its own thread
    in again, so code that happens to run meanwhile can edit the document: what was read, or
    how it was refused, may then be about another item, and it is read again."""
    stamp = core.stamp
    for _ in range(_TRIES):
        since = stamp[0]
        try:
            result = read()
        except Exception:
            if stamp[0] == since:
                raise
            continue
        if stamp[0] == since:
            return result
    raise _overtaken("read")


def _edit_error(exc: YAMLError) -> YAMLError:
    """``exc`` as an edit or a pointer raises it: a :class:`LimitError` or a plain
    :class:`EditError`, whatever the backend made of the refusal."""
    if isinstance(exc, LimitError) or (
        isinstance(exc, EditError) and not isinstance(exc, PatchError)
    ):
        return exc
    kind = LimitError if exc.category == "limit" else EditError
    return kind(
        exc.message,
        category=exc.category,
        line=exc.line,
        column=exc.column,
        offset=exc.offset,
    )


class _Refusals:
    """Raise what an edit or a pointer call is refused with as :func:`_edit_error` has it."""

    __slots__ = ()

    def __enter__(self) -> None:
        return None

    def __exit__(self, kind: Any, exc: Any, tb: Any) -> None:
        if isinstance(exc, YAMLError):
            error = _edit_error(exc)
            if error is not exc:
                raise error from None


_REFUSALS = _Refusals()


def _change(core: _Core, edit: Callable[[Any, int], Any]) -> Any:
    """``edit(handle, since)``: the check of a view and the edit it allows. The handle makes
    the edit only if its version is still ``since``, and says None if it is not."""
    h, stamp = core.h, core.stamp
    with _REFUSALS:
        for _ in range(_TRIES):
            result = edit(h, stamp[0])
            if result is not None:
                return result
        raise _overtaken("make this edit, which was not made")


def _overtaken(what: str) -> YAMLError:
    return YAMLError(f"the document was edited during each of {_TRIES} tries to {what}")


def _write(core: _Core, value: Any, edit: Callable[[Any, Any], Any], pure: bool = False) -> Any:
    """Make the edit ``edit(handle, since)`` of ``value`` (see :func:`_change`); call it with
    the stream lock held. ``edit`` finds its place in the document itself, since it may be run
    again.

    This and :func:`_through_pure` are where an edit the native engine does not make is made by
    the pure editor, so that both backends write the same bytes: comment writes (``pure``), a
    collection or tagged key at a position (``pure``), and styles on a value whose nodes no
    path can name."""
    # Only the pure ``Prepared`` has ``hinted``.
    if (pure or hasattr(value, "hinted")) and hasattr(core.h, "reload"):
        # ``reload`` does the comparing for the twin.
        with _REFUSALS:
            return _through_pure(core, lambda twin: edit(twin, None))
    return _change(core, edit)


def _within_size(core: _Core, value: Any) -> bool:
    """Whether ``value``, however it is written, leaves the document within its size limit.

    The engine writes a value without its styles when the styled text is refused, so near the
    size limit a block scalar would come out quoted. The pure editor refuses it, as it should,
    and so makes the edit there."""
    most = core.limits.input_size
    if most is None:
        return True
    with core.lock:
        size = len(core.h.emit())
    return size + _styles.rendered_bound(value, size) <= most


# How often a read or an edit is tried again because the document was edited under it. Each new
# try needs another such edit, so only code that edits the document every time it runs gets
# this far.
_TRIES = 8


def _through_pure(core: _Core, edit: Callable[[Any], Any]) -> Any:
    """Run ``edit`` on a pure handle of the stream; call it with the stream lock held.

    With the native backend the stream's bytes are read by the pure editor, edited, and read
    back into the native handle; nothing changes when ``edit`` raises, or when the result is
    over one of the document's limits.

    The stream lock lets its own thread in again, so code that happens to run meanwhile (a
    finalizer, a signal handler) can edit the document. The handle then refuses the result,
    which was made from the older text, and the edit is made again from the new one."""
    h = core.h
    if not hasattr(h, "reload"):  # only the native handle can, and needs to
        return edit(h)
    from ._pure._handle import parse

    for _ in range(_TRIES):
        data, edits = h.emit_counted()
        twin = parse(data, Limits.none())
        twin._p.limits = core.limits
        try:
            result = edit(twin)
        except Exception:
            if h.edits() == edits:
                raise
            continue  # the text it was refused for is gone
        # A patch may follow, which tells by the version whether views are stale.
        if h.reload(twin.emit(), bool(twin.version()), edits):
            return result
    raise _overtaken("make this edit, which was not made")


def _comment_text(value: Any, what: str) -> str:
    """One line of comment without its ``#``."""
    if not isinstance(value, str):
        raise TypeError(f"{what} must be a str or None, not {type(value).__name__}")
    value = str.__add__(value, "").rstrip(" \t")
    if not _COMMENT_CHARS(value):
        raise ValueError(f"{what} holds a character a comment cannot hold")
    marked = value.lstrip(" \t")
    if marked.startswith("#"):
        value = marked[1:].removeprefix(" ")
    return value


_COMMENT_CHARS = re.compile(
    "[\t -~\xa0-\u2027\u202a-\ud7ff\ue000-\ufefe\uff00-\ufffd\U00010000-\U0010ffff]*"
).fullmatch


def _all_or_nothing(core: _Core, steps: Callable[[], None]) -> None:
    """Run ``steps``, edits made one after another: if one is refused, the document is left as
    it was before the first. Every value they write is converted before this is called."""
    with core.lock:
        h = core.h
        saved = h.emit()
        try:
            steps()
        except BaseException:
            if h.emit() != saved:
                if hasattr(h, "reload"):
                    h.reload(saved, True, h.edits())
                else:
                    h.restore(saved)
                core.invalidate()
            raise


class _Unchanged(enum.Enum):
    UNCHANGED = "unchanged"

    def __repr__(self) -> str:
        return self.value


_UNCHANGED = _Unchanged.UNCHANGED
_MISSING: Any = object()


def _fill(node: _Node, how: str, value: Any) -> bool:
    """Make an empty or comment-only document hold ``value``, below its comments; False, and
    nothing done, if the document is not empty. ``value`` is prepared."""
    core, d = node._core, node._d
    with core.lock:
        if not Document(core, d, ())._blank():
            return False
        _write(core, value, lambda h, since: h.fill(d, how, value), pure=True)
        core.invalidate()
    return True


def _read_whole(view: Any, kind: str) -> Any:
    """The data of a view of a ``kind``, read in one go, so that what its aliases bring into an
    edit is counted together, not item by item. Another kind of node is left as it is."""
    if view._kind() != kind:
        return view
    data = plain_of(view, _Node)
    return data.value if isinstance(data, Tagged) else data


def _token(key: Any) -> Any:
    """The path token for a mapping key: text as it is, other scalars as themselves."""
    if isinstance(key, (str, int, float, tuple, FrozenMapping, Tagged)) or key is None:
        return key
    raise TypeError(f"{type(key).__name__} cannot be a YAML mapping key here")


class _Node:
    """What a document and its views have in common: a place in the stream."""

    __slots__ = ("_core", "_d", "_path", "_tick")
    __hash__ = None  # type: ignore[assignment]

    def __init__(self, core: _Core, d: int, path: tuple) -> None:
        self._core = core
        self._d = d
        self._path = path
        self._tick = core.tick

    # -- plumbing

    def _h(self) -> Any:
        core = self._core
        # Code run between an edit and the note of it (a finalizer, a signal handler) finds
        # the books behind the document: which items moved is not known yet, so no view is good.
        if core.stamp[0] != core.version:
            core.invalidate()
        if self._tick != core.tick and core.stale(self._d, self._path, self._tick):
            raise StaleViewError
        return core.h

    def _kind(self) -> str:
        raise NotImplementedError

    def _view(self, path: tuple, tick: int) -> Any:
        """The value at ``path``: plain data for a scalar, a view for a collection.

        ``tick`` is the books' tick from before ``path`` was worked out: a view is as old as
        that, so an edit made while the backend was reading leaves it stale."""
        # One call: the kind, and the value too when it is a scalar.
        kind, value = self._core.h.read(self._d, path)
        if kind == "scalar":
            return value
        cls = MappingView if kind == "mapping" else SequenceView
        view = cls(self._core, self._d, path)
        view._tick = tick
        return view

    def _length(self, h: Any) -> int:
        if self._kind() == "empty":
            return 0
        return h.length(self._d, list(self._path))

    def _index(self, h: Any, key: Any) -> int:
        """A sequence index made non-negative; out-of-range ones fail where the backend does."""
        if isinstance(key, bool) or not isinstance(key, int):
            raise TypeError(f"sequence indices must be integers, not {type(key).__name__}")
        if key < 0:
            key += self._length(h)
            if key < 0:
                raise IndexError("sequence index out of range")
        return key

    def _keyed(self, key: Any) -> tuple[str, tuple, Any]:
        """``(kind, path, handle)`` of the child ``key`` of this node, the handle having passed
        the staleness check."""
        kind = self._kind()
        h = self._h()
        if kind == "empty":
            raise KeyError(key)
        if kind == "mapping":
            return kind, (*self._path, _token(key)), h
        if kind == "sequence":
            return kind, (*self._path, str(self._index(h, key))), h
        raise TypeError("a scalar has no items")

    # -- mapping and sequence protocol, by what the node is

    def __getitem__(self, key: Any) -> Any:
        if isinstance(key, slice):
            self._h()
            if self._kind() != "sequence":
                raise TypeError("only a sequence can be sliced")
            wanted = slice(
                *(None if x is None else index(x) for x in (key.start, key.stop, key.step))
            )

            def read_slice() -> list:
                tick = self._core.tick
                h = self._h()
                indices = range(*wanted.indices(self._length(h)))
                # One read, so that what its aliases bring in again is counted together.
                items, nested = h.items(self._d, list(self._path), list(indices))
                for p in nested:
                    items[p] = self._view((*self._path, str(indices[p])), tick)
                return items

            with self._core.lock:
                return _steady(self._core, read_slice)
        if type(key) not in _PLAIN:
            key = plain_key(key)

        def read() -> Any:
            tick = self._core.tick
            path = self._keyed(key)[1]
            return self._view(path, tick)

        with self._core.lock:
            return _steady(self._core, read)

    def __setitem__(self, key: Any, value: Any) -> None:
        if isinstance(key, slice):
            raise TypeError("slice assignment is not supported")
        if type(key) not in _PLAIN:
            key = plain_key(key)
        if not self._path and self._kind() == "empty" and self._start(key, value):
            return
        self._set(key, _prepared(self._core, value))

    def _set(self, key: Any, value: Any) -> None:
        """Set ``key`` to ``value``, already converted."""
        with self._core.lock:
            path: tuple = ()

            def edit(h: Any, since: int | None) -> bool | None:
                nonlocal path
                path = self._keyed(key)[1]
                return h.set(self._d, path, value, since)

            # True when the edit could move or replace a collection, which strands views.
            if _write(self._core, value, edit):
                self._core.record(self._d, path)

    def _start(self, key: Any, value: Any) -> bool:
        """The first entry of an empty document; False if it is no longer empty."""
        if not isinstance(key, str):
            raise TypeError("only a str key can start a mapping in an empty document")
        if isinstance(value, _Node):
            value = value.to_python()
        return _fill(self, "set", _prepared(self._core, {key: value}, pure=True))

    def set_comment(
        self,
        key: Any,
        *,
        eol: str | None | _Unchanged = _UNCHANGED,
        above: str | None | _Unchanged = _UNCHANGED,
    ) -> None:
        """Write the comments of the entry ``key`` (an index in a sequence).

        ``eol`` is the comment at the end of the entry's line and ``above`` the comment lines
        over it, one line of text for each line of ``above``. A string replaces what is there,
        None removes it, and an argument not given leaves it as it is. The ``#`` may be written
        or left out, so what ``.eol`` and ``.above`` read can be passed back.

        A comment that has no place (after an entry that shares its line with what follows, or
        above one that does not start its line) is an :class:`EditError` (``refused-comment``)
        and nothing changes."""
        if isinstance(key, slice):
            raise TypeError("a comment belongs to one entry, not to a slice")
        if type(key) not in _PLAIN:
            key = plain_key(key)
        changes: dict[str, Any] = {}
        if above is not _UNCHANGED:
            lines = [] if above is None else above
            if isinstance(lines, str):
                lines = lines.removesuffix("\n").split("\n")
            elif lines:
                raise TypeError(f"above must be a str or None, not {type(above).__name__}")
            changes["above"] = [_comment_text(line, "above") for line in lines]
        if eol is not _UNCHANGED:
            changes["eol"] = None if eol is None else _comment_text(eol, "eol")
        if not changes:
            raise TypeError("set_comment needs eol= or above=")
        with self._core.lock:

            def edit(h: Any, since: int | None) -> bool | None:
                return h.set_comment(self._d, list(self._keyed(key)[1]), changes, since)

            _write(self._core, changes, edit, pure=True)

    def __delitem__(self, key: Any) -> None:
        if isinstance(key, slice):
            raise TypeError("slice deletion is not supported")
        if type(key) not in _PLAIN:
            key = plain_key(key)
        with self._core.lock:
            kind = ""
            path: tuple[Any, ...] = ()

            def edit(h: Any, since: int) -> bool | None:
                nonlocal kind, path
                kind, path, _ = self._keyed(key)
                return h.remove(self._d, path, since)

            _change(self._core, edit)
            if kind == "sequence":
                self._core.record(self._d, self._path, int(path[-1]))
            self._core.record(self._d, path)

    def __len__(self) -> int:
        with self._core.lock:
            return _steady(self._core, lambda: self._length(self._h()))

    def __iter__(self) -> Iterator[Any]:
        def read() -> Iterator[Any]:
            h = self._h()
            kind = self._kind()
            if kind == "empty":
                return iter(())
            if kind == "mapping":
                return iter(h.keys(self._d, list(self._path)))
            if kind == "sequence":
                return self._items(self._length(h))
            raise TypeError("a scalar is not iterable")

        with self._core.lock:
            return _steady(self._core, read)

    def _items(self, count: int) -> Iterator[Any]:
        # Each item is read under the lock after the view is checked again: another thread's edit
        # between two items must not be read through a stale position. A sequence that shrank
        # ends the loop, as a list would.
        for i in range(count):

            def read(i: int = i) -> Any:
                tick = self._core.tick
                self._h()
                return self._view((*self._path, str(i)), tick)

            with self._core.lock:
                try:
                    item = _steady(self._core, read)
                except IndexError:
                    return
            yield item

    def __contains__(self, key: Any) -> bool:
        # A sequence compares its items with ``key`` as given, outside the lock.
        name, unfit = key, None
        if type(key) not in _PLAIN:
            try:
                name = plain_key(key)
            except TypeError as exc:
                unfit = exc  # it names no key, but a sequence may still hold it

        def read() -> bool | None:
            kind = self._kind()
            h = self._h()
            if kind == "mapping":
                if unfit is not None:
                    raise unfit.with_traceback(None)
                path = (*self._path, _token(name))
                try:
                    h.kind(self._d, list(path))
                except (KeyError, IndexError):
                    return False
                return True
            if kind == "sequence":
                return None
            if kind == "empty":
                return False
            raise TypeError("a scalar has no items")

        with self._core.lock:
            found = _steady(self._core, read)
        if found is None:
            return any(v is key or v == key for v in self)
        return found

    def __eq__(self, other: Any) -> Any:
        if isinstance(other, _Node):
            other = other._held()
        return self._held() == other

    def __repr__(self) -> str:
        try:
            shown = repr(self._held())
        except StaleViewError:
            shown = "stale"
        return f"<{type(self).__name__} {shown}>"

    # A copy of a document or a view is plain data, as ``to_python`` gives it: the live handle
    # behind it cannot be duplicated, and a copy that kept writing into the same text would
    # not be one. ``parse(bytes(doc))`` makes an independent document.
    def __copy__(self) -> Any:
        return self.to_python()

    def __deepcopy__(self, memo: Any) -> Any:
        return self.to_python()

    # -- reading and facts

    def _held(self) -> Any:
        """The data the node holds, for comparing and printing. These never go through a
        ``to_python`` of the caller's, whose result could hold this very node."""
        return _Node.to_python(self)

    def to_python(self) -> Any:
        """The node as plain Python data, as ``loads`` would read it."""
        with self._core.lock:
            return _steady(self._core, lambda: self._h().value(self._d, list(self._path)))

    def _info(self) -> tuple:
        with self._core.lock:
            return _steady(self._core, lambda: self._h().info(self._d, list(self._path)))

    @property
    def style(self) -> str:
        """``"block"`` or ``"flow"`` for a collection (``"alias"`` for an alias)."""
        return self._info()[0]

    @property
    def tag(self) -> str | None:
        """The explicit tag written on the node, resolved to its full form, or None."""
        return self._info()[1]

    @property
    def anchor(self) -> str | None:
        """The anchor name written on the node (no ``&``), or None."""
        return self._info()[2]

    @property
    def above(self) -> str | None:
        """The comment lines above the node, as written (with their ``#``) and joined with
        ``"\\n"``, or None.

        A mapping entry owns the comments around its key, so a mapping value reads those. A
        comment directly above the first entry of a document belongs to that entry; the
        document itself reads the comments before ``---`` and those set apart from the
        content by a blank line.

        Read-only; :meth:`set_comment` writes it."""
        return self._info()[3][0]

    @property
    def eol(self) -> str | None:
        """The comment at the end of the node's line (for ``a:  # c`` over a collection, the
        one after the colon), with its ``#``, or None.

        Read-only; :meth:`set_comment` writes it."""
        return self._info()[3][1]

    @property
    def below(self) -> str | None:
        """The comment lines directly after a block entry that are indented more than its key
        or ``-``; they belong to that entry, not to the one below. Else None.

        Read-only."""
        return self._info()[3][2]

    @property
    def position(self) -> Position | None:
        """Line and column where the node starts, or None when it has no place in the text."""
        _, _, _, _, line, column = self._info()
        return None if line is None else Position(line, column)


class MappingView(_Node, MutableMapping):
    """A live view of a mapping in a document; edits write through, keeping the text around."""

    __slots__ = ()
    __hash__ = None  # type: ignore[assignment]

    def _kind(self) -> str:
        return "mapping"

    def clear(self) -> None:
        # The keys are read once; each entry is then removed by name.
        if self._kind() == "empty":
            return
        with self._core.lock:
            keys = _steady(self._core, lambda: self._h().keys(self._d, list(self._path)))

            def steps() -> None:
                for key in reversed(keys):  # an alias goes before its anchor
                    del self[key]

            _all_or_nothing(self._core, steps)

    def update(self, other: Any = (), /, **kwargs: Any) -> None:
        """As ``dict.update``, all or nothing."""
        if isinstance(other, _Node):
            other = _read_whole(other, "mapping")
        given = _Given()
        MutableMapping.update(given, other, **kwargs)  # type: ignore[call-overload]
        # Every key and value is read before the first is written.
        pairs = []
        for key, value in given.pairs:
            if type(key) not in _PLAIN:
                key = plain_key(key)
            pairs.append((key, value))
        if pairs and self._kind() == "empty":
            if not all(isinstance(key, str) for key, _ in pairs):
                raise TypeError("only a str key can start a mapping in an empty document")
            first = {k: plain_of(v, _Node) if isinstance(v, _Node) else v for k, v in pairs}
            if _fill(self, "set", _prepared(self._core, first, pure=True)):
                return
        ready = [(key, _prepared(self._core, value)) for key, value in pairs]

        def steps() -> None:
            for key, value in ready:
                self._set(key, value)

        _all_or_nothing(self._core, steps)

    def insert(self, index: int, key: Any, value: Any) -> None:
        """Add ``key: value`` before the entry at position ``index``, counted as
        ``list.insert`` counts: negative from the end, past the end appends. A key the mapping
        already has is a :class:`YAMLError` (``duplicate-key``); nothing moves."""
        if isinstance(index, bool) or not isinstance(index, int):
            raise TypeError(f"a position must be an integer, not {type(index).__name__}")
        index = int.__add__(index, 0)
        key = _token(plain_key(key))
        if self._kind() == "empty" and self._start(key, value):
            return
        pure = isinstance(key, _PURE_KEYS)
        value = _prepared(self._core, value, pure=pure)
        with self._core.lock:

            def edit(h: Any, since: int | None) -> bool | None:
                at = index
                current = self._h()
                if at < 0:
                    at = max(0, at + self._length(current))
                at = min(at, sys.maxsize)
                return h.insert_entry(self._d, list(self._path), at, key, value, since)

            _write(self._core, value, edit, pure=pure)

    def pop(self, key: Any, default: Any = _MISSING) -> Any:
        """Remove ``key`` and return its value as plain data (``default``, if given, when the
        key is not there). The value is read before anything is removed."""
        if type(key) not in _PLAIN:
            key = plain_key(key)
        with self._core.lock:
            try:
                value = self[key]
            except KeyError:
                if default is _MISSING:
                    raise
                return default
            if isinstance(value, _Node):
                value = value.to_python()
            del self[key]
            return value

    def popitem(self) -> tuple[Any, Any]:
        with self._core.lock:
            keys = []
            if self._kind() != "empty":
                keys = _steady(self._core, lambda: self._h().keys(self._d, list(self._path)))
            if not keys:
                raise KeyError("popitem(): mapping is empty")
            key = keys[-1]
            return key, self.pop(key)

    def __eq__(self, other: Any) -> Any:
        return _Node.__eq__(self, other)


class SequenceView(_Node, MutableSequence):
    """A live view of a sequence in a document; edits write through, keeping the text around."""

    __slots__ = ()
    __hash__ = None  # type: ignore[assignment]

    def _kind(self) -> str:
        return "sequence"

    def clear(self) -> None:
        with self._core.lock:

            def steps() -> None:
                for i in reversed(range(len(self))):
                    del self[i]

            _all_or_nothing(self._core, steps)

    def reverse(self) -> None:
        """Reverse a sequence of scalars, all or nothing. Comments stay where they are. A
        sequence that holds a collection is refused (:class:`EditError`): writing it anew
        would lose its comments and layout."""
        with self._core.lock:
            values = list(self)
            if any(isinstance(value, _Node) for value in values):
                raise EditError("reverse() works only on a sequence of scalars", category="other")
            # What aliases stand for is written out, so it is held to the limits as one read.
            self._held()

            def steps() -> None:
                for i, value in enumerate(reversed(values)):
                    self[i] = value

            _all_or_nothing(self._core, steps)

    def extend(self, values: Iterable[Any]) -> None:
        """Append each of ``values``, all or nothing."""
        # Read and converted before the first is written.
        if isinstance(values, _Node):
            values = _read_whole(values, "sequence")
        ready = [_prepared(self._core, value) for value in list(values)]

        def steps() -> None:
            for value in ready:
                self._append(value)

        _all_or_nothing(self._core, steps)

    def __eq__(self, other: Any) -> Any:
        return _Node.__eq__(self, other)

    def pop(self, index: int = -1) -> Any:
        """Remove the item at ``index`` and return it as plain data. The value is read before
        anything is removed."""
        if isinstance(index, int) and not isinstance(index, bool):
            index = int.__add__(index, 0)
        with self._core.lock:
            at = _steady(self._core, lambda: self._index(self._h(), index))
            value = self[at]
            if isinstance(value, _Node):
                value = value.to_python()
            del self[at]
            return value

    def insert(self, index: int, value: Any) -> None:
        # Read as a plain int now: comparing another object would run its code under the lock.
        index = int.__add__(index, 0) if isinstance(index, int) else operator.index(index)
        value = _prepared(self._core, value)
        with self._core.lock:
            at = 0

            def edit(h: Any, since: int | None) -> bool | None:
                nonlocal at
                at = index
                current = self._h()
                if at < 0:
                    at = max(0, at + self._length(current))
                at = min(at, sys.maxsize)
                return h.insert(self._d, list(self._path), at, value, since)

            _write(self._core, value, edit)
            # The items from `at` on moved, unless this went past the end (views cannot be
            # there).
            self._core.record(self._d, self._path, at)

    def append(self, value: Any) -> None:
        # One call into the backend: the length is not read first, so two threads appending
        # never choose the same place.
        self._append(_prepared(self._core, value))

    def _append(self, value: Any) -> None:
        with self._core.lock:

            def edit(h: Any, since: int | None) -> bool | None:
                self._h()
                return h.insert(self._d, list(self._path), sys.maxsize, value, since)

            _write(self._core, value, edit)


class _Given:
    """Takes what ``MutableMapping.update`` would write, in its order."""

    def __init__(self) -> None:
        self.pairs: list[tuple[Any, Any]] = []

    def __setitem__(self, key: Any, value: Any) -> None:
        self.pairs.append((key, value))


class _EmptyRoot(MappingView):
    """What an empty or comment-only document answers the methods of a mapping with: one with
    no entries, which its first one turns into a block mapping."""

    __slots__ = ()

    def _kind(self) -> str:
        return Document(self._core, self._d, ())._kind()


_MAPPING_API = frozenset(
    {"clear", "get", "insert", "items", "keys", "pop", "popitem", "setdefault", "update", "values"}
)
_SEQUENCE_API = frozenset(
    {
        "append",
        "clear",
        "count",
        "extend",
        "index",
        "insert",
        "pop",
        "remove",
        "reverse",
    }
)


class _Documents(Sequence):
    """The documents of a stream, each a :class:`Document` that shares the stream."""

    __slots__ = ("_core",)

    def __init__(self, core: _Core) -> None:
        self._core = core

    def __len__(self) -> int:
        return self._core.h.count()

    def __repr__(self) -> str:
        return f"<documents of a stream: {len(self)}>"

    def __getitem__(self, index: Any) -> Any:
        n = len(self)
        if isinstance(index, slice):
            return [Document(self._core, i, ()) for i in range(*index.indices(n))]
        if isinstance(index, bool) or not isinstance(index, int):
            raise TypeError("document indices must be integers")
        index = int.__add__(index, 0)
        if index < 0:
            index += n
        if not 0 <= index < n:
            raise IndexError("document index out of range")
        return Document(self._core, index, ())


class Document(_Node):
    """A YAML stream that writes back byte for byte, edited in place.

    A document behaves as the root of its first document (or of document ``d`` when taken from
    :attr:`documents`): ``doc["a"]["b"] = 1``, ``del doc["k"]``, ``len(doc)``, iteration and
    ``in``. ``str(doc)``, ``bytes(doc)`` and :meth:`dump` write the whole stream. An empty or
    comment-only document has no entries; setting a ``str`` key, or a merge patch, makes it a
    block mapping below its comments.

    ``==`` and ``repr`` of a document do not use an overridden ``to_python()``, while dumps,
    copies and edits do.
    """

    __slots__ = ("_root",)

    def __init__(self, core: _Core, d: int, path: tuple) -> None:
        super().__init__(core, d, path)
        self._root: tuple[int, str] | None = None

    def _kind(self) -> str:
        # What the root is changes only with an edit that moves the tick (a patch, say), so the
        # answer is kept for as long as the tick stays. The tick is read first: an edit landing
        # between the two reads leaves a note that is already out of date.
        core = self._core
        tick = core.tick
        known = self._root
        if known is not None and known[0] == tick:
            return known[1]
        try:
            kind = core.h.kind(self._d, ())
        except (KeyError, IndexError):  # no such document, or one with no content at all
            kind = "scalar"
        if kind == "scalar" and self._blank():
            kind = "empty"
        self._root = (tick, kind)
        return kind

    def _blank(self) -> bool:
        """Whether the document holds nothing: no content, or only comments and markers."""
        h, d = self._core.h, self._d
        if d >= h.count():
            return d == 0
        try:
            _, tag, anchor = h.info(d, [])[:3]
            line, column, end_line, end_column = h.locate(d, [])[:4]
        except (KeyError, IndexError):
            return True
        return tag is None and anchor is None and (line, column) == (end_line, end_column)

    def __bool__(self) -> bool:
        kind = self._kind()
        if kind == "scalar":
            return bool(self.to_python())
        return kind != "empty" and len(self) > 0

    @property
    def root(self) -> MappingView | SequenceView | str | int | float | bool | bytes | Tagged | None:
        """The root of the document: a view for a mapping or a sequence, plain data for a
        scalar, None for an empty document. Narrow it with ``isinstance`` to use the methods of
        a mapping or a sequence with their types."""
        kind = self._kind()
        if kind == "mapping":
            return MappingView(self._core, self._d, ())
        if kind == "sequence":
            return SequenceView(self._core, self._d, ())
        return None if kind == "empty" else self.to_python()

    if TYPE_CHECKING:
        # The methods of a dict or a list that the root answers, declared so that type
        # checkers know them and refuse any other name.
        def get(self, key: Any, default: Any = None) -> Any: ...
        def keys(self) -> KeysView[Any]: ...
        def values(self) -> ValuesView[Any]: ...
        def items(self) -> ItemsView[Any, Any]: ...
        def setdefault(self, key: Any, default: Any = None) -> Any: ...
        def update(self, other: Any = (), /, **kwargs: Any) -> None: ...
        def popitem(self) -> tuple[Any, Any]: ...
        def pop(self, key: Any = -1, default: Any = None) -> Any: ...
        def clear(self) -> None: ...
        @overload
        def insert(self, index: int, value: Any, /) -> None: ...
        @overload
        def insert(self, index: int, key: Any, value: Any, /) -> None: ...
        def insert(self, *args: Any) -> None: ...
        def append(self, value: Any) -> None: ...
        def extend(self, values: Iterable[Any]) -> None: ...
        def count(self, value: Any) -> int: ...
        def index(self, value: Any, start: int = 0, stop: int = ...) -> int: ...
        def remove(self, value: Any) -> None: ...
        def reverse(self) -> None: ...

    else:

        def __getattr__(self, name: str) -> Any:
            # `doc.keys()`, `doc.append(x)`: whatever the root is, it answers its methods.
            if name in _MAPPING_API or name in _SEQUENCE_API:
                kind = self._kind()
                if kind in ("mapping", "empty") and name in _MAPPING_API:
                    view = MappingView if kind == "mapping" else _EmptyRoot
                    return getattr(view(self._core, self._d, ()), name)
                if kind == "sequence" and name in _SEQUENCE_API:
                    return getattr(SequenceView(self._core, self._d, ()), name)
            raise AttributeError(f"{type(self).__name__!r} object has no attribute {name!r}")

    def _held(self) -> Any:
        return Document.to_python(self)

    def to_python(self) -> Any:
        """The document as plain Python data, as ``loads`` would read it."""
        if self._core.h.count() <= self._d:
            return None
        try:
            return super().to_python()
        except KeyError:
            return None

    @property
    def encoding(self) -> str:
        """The codec the input was read in (``"utf-8"``, ``"utf-16-le"``, ...)."""
        return self._core.h.encoding

    @property
    def documents(self) -> Sequence[Document]:
        """Every document of the stream, as handles that share it."""
        return _Documents(self._core)

    def __bytes__(self) -> bytes:
        return bytes(self._core.h.emit())

    def __str__(self) -> str:
        h = self._core.h
        return bytes(h.emit()).decode(h.encoding)

    def dump(self, fp: SupportsWrite[str] | SupportsWrite[bytes]) -> None:
        """Write the stream to an open file: bytes to a binary file, text to a text file."""
        binary = _is_binary(fp)
        fp.write(bytes(self) if binary else str(self))  # type: ignore[arg-type]

    def at(self, pointer: str) -> Any:
        """The value at an RFC 6901 pointer (``"/spec/containers/0/image"``): plain data for a
        scalar, a view for a collection. A missing path raises ``KeyError`` or ``IndexError``,
        a pointer that is refused (two keys read that way, say) :class:`EditError`."""
        _check_pointer(pointer)
        pointer = str.__str__(pointer)
        d = self._d
        node = Document(self._core, d, ())
        if not pointer:
            return node if node._kind() in ("mapping", "sequence") else node.to_python()
        with self._core.lock:
            # The engine reads the pointer, naming a key by its text; two keys with the same
            # text make it ambiguous, which is refused rather than answered with one of them.
            # What it finds is addressed by the keys' own values, so a view of it is stale when
            # exactly that key goes.
            def read() -> Any:
                tick = self._core.tick
                path = self._core.h.resolve(d, pointer)
                return node._view(tuple(path), tick)

            with _REFUSALS:
                return _steady(self._core, read)

    def locate(self, path: str | Sequence[Any]) -> Location:
        """Where the node at ``path`` is in the text, scalars included.

        ``path`` is an RFC 6901 pointer (``"/spec/containers/0/image"``) or a sequence of keys
        and indices, the form validation libraries report errors in (``("spec", "containers",
        0, "image")``). It is the place where the node starts: for a mapping value, where the
        value starts (a block collection under a key starts at its first entry, or at its
        anchor or tag when it has one). Lines and columns are 1-based, as in
        :class:`YAMLError`. A missing path raises ``KeyError`` or ``IndexError``, as :meth:`at`
        does.
        """
        d = self._d
        if isinstance(path, str):
            _check_pointer(path)
            path = str.__str__(path)
            steps = None
        else:
            if isinstance(path, (bytes, bytearray)) or not isinstance(path, Iterable):
                raise TypeError(
                    f"a path is a pointer or a sequence of keys, not {type(path).__name__}"
                )
            # The caller's own iterable is read, and its keys checked, before the stream's
            # lock is taken: nothing of theirs runs while another thread waits for it.
            steps = [_token(plain_key(key)) for key in path]
        h = self._core.h

        def read() -> Location:
            if not 0 <= d < h.count():
                raise IndexError("document index out of range")
            # One walk down the document: a sequence step takes an index (a negative one counts
            # from the end), a mapping step the exact key.
            at = list(h.resolve(d, path)) if steps is None else steps
            line, column, end_line, end_column, (above, eol, below) = h.locate(d, at)
            return Location(
                line=line,
                column=column,
                end_line=end_line,
                end_column=end_column,
                above=above,
                eol=eol,
                below=below,
            )

        with self._core.lock, _REFUSALS:
            return _steady(self._core, read)

    def patch(self, ops: str | bytes | bytearray | memoryview | Iterable[Any]) -> None:
        """Apply an RFC 6902 patch, all or nothing.

        ``ops`` is an iterable of operation dicts (``{"op": "add", "path": "/a/b",
        "value": 1}``), or JSON text as ``str`` or bytes. Pointers read keys by their text. On
        any failure the document is left exactly as it was and a :class:`PatchError` names the
        operation and the reason. After a patch that changed something, views taken before it
        are stale.
        """
        self._apply("patch", ops)

    def merge_patch(self, patch: Any) -> None:
        """Apply an RFC 7396 merge patch, all or nothing, as :meth:`patch` does.

        ``patch`` is a JSON-shaped value (``None`` members delete). A ``str`` or bytes is JSON
        text, as for :meth:`patch`: to make the root a string, pass it as JSON (``'"x"'``).
        """
        self._apply("merge_patch", patch)

    def _apply(self, how: str, patch: Any) -> None:
        core, d = self._core, self._d
        if isinstance(patch, _Node):
            patch = plain_of(patch, _Node)
        text = isinstance(patch, (str, bytes, bytearray, memoryview))
        if text:
            patch = read_json(patch, core.limits)
        elif how == "patch" and isinstance(patch, Iterable) and not isinstance(patch, Mapping):
            patch = list(patch)
        if how == "merge_patch" and Document(core, d, ())._blank():
            try:
                if _fill(self, how, _prepared(core, patch, pure=True)):
                    return
            except (EditError, LimitError) as exc:
                if isinstance(exc, PatchError):
                    raise
                raise PatchError(exc.message, category=exc.category) from None
        try:
            plain = type(patch) in _PLAIN
            patch = core.h.prepare(patch) if plain else _prepared(core, patch)
            if hasattr(patch, "hinted") and hasattr(core.h, "reload"):
                # A patch writes values its own way, so the hints are dropped.
                from ._pure._prepare import restyle

                patch = core.h.prepare(restyle(patch.value, True))
        except LimitError as exc:
            if not text:
                raise
            # Text is refused as the patch it is, whichever limit it goes past.
            raise PatchError(exc.message, category="limit") from None
        with core.lock:
            before = core.h.version()
            try:
                getattr(core.h, how)(d, patch)
            except EditError as exc:
                if isinstance(exc, PatchError):
                    raise
                raise PatchError(exc.message, category=exc.category) from None
            if core.h.version() != before:
                core.invalidate()

    def __repr__(self) -> str:
        return f"<Document {self._held()!r}>"


def _check_pointer(pointer: Any) -> None:
    if not isinstance(pointer, str):
        raise TypeError(f"a pointer is a str, not {type(pointer).__name__}")
    if pointer and not pointer.startswith("/"):
        raise EditError(
            f"a JSON Pointer must be empty or start with '/', as in '/spec/ports'; got {pointer!r}",
            category="patch-invalid",
        )


def _is_binary(fp: Any) -> bool:
    import io

    if isinstance(fp, (io.RawIOBase, io.BufferedIOBase)):
        return True
    if isinstance(fp, io.TextIOBase):
        return False
    return "b" in getattr(fp, "mode", "")


_DEFAULT_LIMITS = Limits()

# Lets ``dumps`` write a document or a view as its current value.
_api._NODE = _Node
_api._DOCUMENT = Document


def parse(data: str | bytes | bytearray | memoryview, *, limits: Limits | None = None) -> Document:
    """Read ``data`` as a lossless document.

    ``str(doc)`` and ``bytes(doc)`` give the input back byte for byte until it is edited, and
    after an edit differ from it only where the edit was. Bytes keep their encoding and byte
    order mark.

    Raises:
        YAMLError: the text is not valid YAML or goes past a limit.
        TypeError: ``data`` is neither text nor bytes, or ``limits`` is not a ``Limits``.
        NotImplementedError: the active backend has no lossless documents yet.
    """
    if limits is None:
        limits = _DEFAULT_LIMITS
    elif not isinstance(limits, Limits):
        raise TypeError(f"limits must be a Limits, not {type(limits).__name__}")
    if not isinstance(data, (str, bytes, bytearray, memoryview)):
        raise TypeError(f"expected str or bytes, not {type(data).__name__}")
    impl = _api._impl
    make = getattr(impl, "parse", None)
    if make is None:
        raise NotImplementedError("the active backend has no lossless documents yet")
    return Document(_Core(make(data, limits), limits), 0, ())
