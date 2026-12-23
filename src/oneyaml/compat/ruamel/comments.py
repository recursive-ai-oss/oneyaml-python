"""``CommentedMap`` and ``CommentedSeq``: what a round-trip load returns.

They are a ``dict`` and a ``list``, so reading, ``len``, iteration, ``==`` and ``json.dumps`` work
as on the plain types, at the plain types' speed. A loaded tree remembers the document it came
from; when it is dumped, the document is edited to match the tree, so what the program did not
change keeps its bytes. The mutating methods below only note that something changed.

``yaml_set_start_comment``, ``yaml_set_comment_before_after_key`` and ``yaml_add_eol_comment``
take effect when the data is dumped, into a loaded document as into data built in the program;
the comments already in a document are kept. ``lc`` gives the lines and columns of a loaded tree
as it was read.
"""

from __future__ import annotations

from collections.abc import ItemsView, KeysView, ValuesView
from copy import deepcopy
from threading import Lock
from typing import Any

from ..._document import parse
from ..._errors import EditError
from .scalarstring import check_anchor_name

__all__ = ["CommentedMap", "CommentedSeq", "LineCol"]


class _Source:
    """The document a loaded tree came from, shared by every container of the tree."""

    __slots__ = ("changed", "claim", "dirty", "doc", "limits", "pristine", "raw")

    def __init__(self, raw: Any, doc: Any, limits: Any) -> None:
        self.raw = raw  # the input, to read again once a dump has taken ``doc`` to edit
        self.doc = doc  # the document as loaded; only the dump that takes ``claim`` edits it
        self.limits = limits
        self.changed = False  # some container of the tree was mutated
        self.claim = Lock()  # taken once, by the first dump that edits, and never released
        self.dirty = False  # ``doc`` holds, or is about to hold, the edits of a dump
        self.pristine: Any = None  # the document as read, for positions once ``doc`` is edited


class _Extras:
    """Comments, flow/block choice and anchor of one container (made when first needed)."""

    __slots__ = ("after", "always_dump", "anchor", "before", "eol", "flow", "start")

    def __init__(self) -> None:
        self.start: list[str] = []
        self.before: dict[Any, list[str]] = {}
        self.after: dict[Any, list[str]] = {}
        self.eol: dict[Any, str] = {}
        self.flow: bool | None = None
        self.anchor: str | None = None
        self.always_dump = False

    # The ``fa`` face (format attributes) and the ``ca`` face (comment attributes) of ruamel.
    def set_flow_style(self) -> None:
        self.flow = True

    def set_block_style(self) -> None:
        self.flow = False

    def flow_style(self, default: bool | None = None) -> bool | None:
        return default if self.flow is None else self.flow

    @property
    def items(self) -> dict:
        return self.eol

    @property
    def comment(self) -> list[str] | None:
        return self.start or None

    @property
    def end(self) -> list:
        return []

    @property
    def pre(self) -> list:
        return []

    def pending(self) -> bool:
        return bool(self.start or self.before or self.after or self.eol)


def _comment_lines(text: str | None, indent: int) -> list[str]:
    if not text:
        return []
    pad = " " * indent
    return [pad + ("# " + ln if ln and not ln.startswith("#") else ln) for ln in text.split("\n")]


def _eol(text: str) -> str:
    text = text.strip()
    return text if text.startswith("#") else "# " + text


class LineCol:
    """Where a loaded container and its entries were in the text, as ruamel's ``lc``: lines
    and columns count from 0. They are those of the document as read; data built in the program
    has none."""

    __slots__ = ("_found", "_node")

    def __init__(self, node: Any) -> None:
        self._node = node
        # The positions and, for a mapping, the index of each key: one pair, set at once, so
        # another thread never finds one without the other.
        self._found: tuple[Any, dict | None] | None = None

    def _read(self) -> tuple[Any, dict | None]:
        found = self._found
        if found is None:
            node = self._node
            path: list = []
            while node._at is not None:
                node, key = node._at
                path.append(str(key) if isinstance(node, list) else key)
            src = node._src
            if src is None or node._d is None:
                return None, None
            path.reverse()
            found = self._found = self._places(src, node._d, path)
        return found

    def _places(self, src: _Source, d: int, path: list) -> tuple[Any, dict | None]:
        """The positions in the document as read, which a dump may be editing."""

        def of(doc: Any) -> tuple[Any, dict | None]:
            h = doc._core.h
            marks = h.marks(d, path)
            if not isinstance(self._node, dict):
                return marks, None
            return marks, {k: i for i, k in enumerate(h.keys(d, path))}

        # A dump says it is about to edit before it does, and edits under this lock. Once it
        # has, the lock is not wanted: what is read is a fresh parse.
        if not src.dirty:
            with src.doc._core.lock:
                if not src.dirty:
                    found = of(src.doc)
                    # A dump made on this thread while the read was under way.
                    if not src.dirty:
                        return found
        if src.pristine is None:
            src.pristine = parse(src.raw, limits=src.limits)
        with src.pristine._core.lock:
            return of(src.pristine)

    @property
    def line(self) -> int | None:
        marks = self._read()[0]
        return None if marks is None else marks[0] - 1

    @property
    def col(self) -> int | None:
        marks = self._read()[0]
        return None if marks is None else marks[1] - 1

    def _entry(self, key: Any) -> tuple:
        marks, keys = self._read()
        if marks is None:
            raise KeyError(key)
        if keys is not None:
            return marks[2][keys[key]]
        if isinstance(key, int) and 0 <= key < len(marks[2]):
            return marks[2][key]
        raise KeyError(key)

    def key(self, key: Any) -> tuple[int, int]:
        """``(line, column)`` of the key ``key`` of a mapping."""
        line, col = self._entry(key)[:2]
        if line is None:
            raise KeyError(key)
        return line - 1, col - 1

    def value(self, key: Any) -> tuple[int, int]:
        """``(line, column)`` of the value of the key ``key``."""
        line, col = self._entry(key)[2:]
        return line - 1, col - 1

    def item(self, index: int) -> tuple[int, int]:
        """``(line, column)`` of the item ``index`` of a sequence."""
        return self.value(index)


class _Mixin:
    """What both containers share: the document link and the comment helpers."""

    __slots__ = ()
    _src: _Source | None
    _d: int | None
    _x: _Extras | None

    def _extras(self) -> _Extras:
        x = self._x
        if x is None:
            x = self._x = _Extras()
        return x

    def _note(self) -> None:
        s = self._src
        if s is not None:
            s.changed = True

    @property
    def lc(self) -> LineCol:
        # Kept, so that asking about every entry reads the positions once.
        lc = self._lc
        if lc is None:
            lc = self._lc = LineCol(self)
        return lc

    @property
    def ca(self) -> _Extras:
        return self._extras()

    @property
    def fa(self) -> _Extras:
        return self._extras()

    def yaml_set_anchor(self, value: str, always_dump: bool = False) -> None:
        """Name the anchor to write for this collection. As in ruamel.yaml it is written when
        the object is held in more than one place, or always with ``always_dump``."""
        check_anchor_name(value)
        x = self._extras()
        x.anchor, x.always_dump = value, always_dump
        self._note()

    def yaml_anchor(self) -> str | None:
        x = self._x
        return None if x is None else x.anchor

    def yaml_set_start_comment(self, comment: str, indent: int = 0) -> None:
        """Comment lines before the first entry."""
        self._extras().start = _comment_lines(comment, indent)
        self._note()

    def yaml_set_comment_before_after_key(
        self,
        key: Any,
        before: str | None = None,
        indent: int = 0,
        after: str | None = None,
        after_indent: int | None = None,
    ) -> None:
        """Comment lines above the entry ``key`` (an index in a sequence) and below its line."""
        x = self._extras()
        if before is not None:
            x.before[key] = _comment_lines(before, indent)
        if after is not None:
            x.after[key] = _comment_lines(after, indent if after_indent is None else after_indent)
        self._note()

    def yaml_add_eol_comment(self, comment: str, key: Any, column: int | None = None) -> None:
        """A comment at the end of the line of the entry ``key``."""
        self._extras().eol[key] = _eol(comment)
        self._note()


class CommentedMap(_Mixin, dict):
    """A mapping read from YAML: a ``dict`` in document order."""

    __slots__ = ("_at", "_d", "_lc", "_src", "_x")

    def __init__(self, *args: Any, **kw: Any) -> None:
        dict.__init__(self, *args, **kw)
        self._src = None
        self._d = None
        self._x = None
        self._at = None
        self._lc = None

    # -- mutation: the same as dict's, plus a note for the next dump

    def __setitem__(self, key: Any, value: Any) -> None:
        self._note()
        dict.__setitem__(self, key, value)

    def __delitem__(self, key: Any) -> None:
        self._note()
        dict.__delitem__(self, key)

    def __ior__(self, other: Any) -> CommentedMap:
        self._note()
        dict.update(self, other)
        return self

    def clear(self) -> None:
        self._note()
        dict.clear(self)

    def pop(self, key: Any, *default: Any) -> Any:
        self._note()
        return dict.pop(self, key, *default)

    def popitem(self) -> tuple[Any, Any]:
        self._note()
        return dict.popitem(self)

    def setdefault(self, key: Any, default: Any = None) -> Any:
        self._note()
        return dict.setdefault(self, key, default)

    def update(self, *args: Any, **kw: Any) -> None:
        self._note()
        dict.update(self, *args, **kw)

    def insert(self, pos: int, key: Any, value: Any, comment: str | None = None) -> None:
        """Put ``key: value`` at position ``pos`` (an existing ``key`` moves there)."""
        self._note()
        items = [(k, v) for k, v in dict.items(self) if k != key]
        if pos < 0:
            pos = max(0, pos + len(items) + 1)
        items.insert(pos, (key, value))
        dict.clear(self)
        dict.update(self, items)
        if comment is not None:
            self.yaml_add_eol_comment(comment, key)

    def update_key_value(self, key: Any) -> None:
        """Move ``key`` to the end, as if it had just been set."""
        if key in self:
            self._note()
            dict.__setitem__(self, key, dict.pop(self, key))

    # -- copies

    def copy(self) -> CommentedMap:
        new = type(self)(dict.items(self))
        new._x = self._x
        return new

    __copy__ = copy

    def __deepcopy__(self, memo: dict) -> CommentedMap:
        new = type(self)()
        memo[id(self)] = new
        for k, v in dict.items(self):
            dict.__setitem__(new, deepcopy(k, memo), deepcopy(v, memo))
        new._x = self._x
        # The copy stays tied to the same document: dumping it edits what differs from the
        # document as it was read.
        new._src = self._src
        new._d = self._d
        new._at = self._at
        return new

    def __reduce__(self) -> Any:
        return (CommentedMap, (dict(self),))


class MergedMap(CommentedMap):
    """A mapping whose text has a ``<<`` merge key. Keys that come through the merge are read
    through it, after its own, as in ruamel.yaml. The ``dict`` itself holds only what is written
    in the file (its own entries and ``<<``), so a write never copies the merged entries in.

    The merged keys are looked up in the merged mappings as they are now."""

    __slots__ = ()

    def _find(self, key: Any) -> tuple[bool, Any]:
        if key != "<<":
            for source in _merged(self):
                if dict.__contains__(source, key):
                    return True, dict.__getitem__(source, key)
        return False, None

    def _view(self) -> dict:
        out: dict = {}
        for source in _merged(self):
            for key, value in dict.items(source):
                if key != "<<":
                    out.setdefault(key, value)
        return out

    def __getitem__(self, key: Any) -> Any:
        found, value = self._find(key)
        if not found:
            raise KeyError(key)
        return value

    def get(self, key: Any, default: Any = None) -> Any:
        found, value = self._find(key)
        return value if found else default

    def __contains__(self, key: object) -> bool:
        return self._find(key)[0]

    def __iter__(self) -> Any:
        return iter(self._view())

    def __reversed__(self) -> Any:
        return reversed(self._view())

    def __len__(self) -> int:
        return len(self._view())

    def keys(self) -> Any:
        return KeysView(self)

    def values(self) -> Any:
        return ValuesView(self)

    def items(self) -> Any:
        return ItemsView(self)

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, dict):
            return NotImplemented
        return self._view() == (other._view() if isinstance(other, MergedMap) else other)

    def __ne__(self, other: object) -> bool:
        equal = self.__eq__(other)
        return equal if equal is NotImplemented else not equal

    __hash__ = None  # type: ignore[assignment]

    def __repr__(self) -> str:
        return repr(self._view())

    def __or__(self, other: Any) -> Any:
        return self._view() | other

    def __ror__(self, other: Any) -> Any:
        return other | self._view()

    # -- writes change the mapping's own entries; a merged entry belongs to the mapping it is in

    def _own_or_refuse(self, key: Any) -> bool:
        """True when ``key`` is written here; a key that only comes through ``<<`` cannot be
        taken out here, and saying so beats a removal that the file would not show."""
        if key != "<<" and dict.__contains__(self, key):
            return True
        if self._find(key)[0]:
            raise EditError(
                f"the key {key!r} comes through '<<' and cannot be removed from this mapping; "
                "remove it from the mapping it is merged from",
                category="refused-alias",
            )
        return False

    def __delitem__(self, key: Any) -> None:
        if not self._own_or_refuse(key):
            raise KeyError(key)
        CommentedMap.__delitem__(self, key)

    def pop(self, key: Any, *default: Any) -> Any:
        if self._own_or_refuse(key):
            return CommentedMap.pop(self, key)
        return dict.pop({}, key, *default)

    def popitem(self) -> tuple[Any, Any]:
        view = self._view()
        if not view:
            raise KeyError("popitem(): dictionary is empty")
        key = next(reversed(view))
        return key, self.pop(key)

    def setdefault(self, key: Any, default: Any = None) -> Any:
        found, value = self._find(key)
        if found:
            return value
        CommentedMap.__setitem__(self, key, default)
        return default

    def clear(self) -> None:
        """Remove the mapping's own entries; ``<<`` and what comes through it stay."""
        for key in [k for k in dict.keys(self) if k != "<<"]:
            CommentedMap.__delitem__(self, key)

    def update_key_value(self, key: Any) -> None:
        if key != "<<" and dict.__contains__(self, key):
            CommentedMap.update_key_value(self, key)

    def __reduce__(self) -> Any:
        return (MergedMap, (dict(dict.items(self)),))


def _merged(node: MergedMap) -> Any:
    """``node`` and every mapping it merges from, nearest first; each one once, so a mapping
    that merges itself ends. No recursion: a chain of merges may be long."""
    seen: set[int] = set()
    stack: list[Any] = [node]
    while stack:
        source = stack.pop()
        if id(source) in seen:
            continue
        seen.add(id(source))
        yield source
        if isinstance(source, MergedMap):
            merge = dict.get(source, "<<")
            if isinstance(merge, dict):
                stack.append(merge)
            elif isinstance(merge, list):
                stack.extend(m for m in reversed(merge) if isinstance(m, dict))


def own(node: Any) -> Any:
    """What the file holds for ``node``, for the code that writes it."""
    return dict(dict.items(node)) if isinstance(node, MergedMap) else node


class CommentedSeq(_Mixin, list):
    """A sequence read from YAML: a ``list``."""

    __slots__ = ("_at", "_d", "_lc", "_src", "_x")

    def __init__(self, *args: Any) -> None:
        list.__init__(self, *args)
        self._src = None
        self._d = None
        self._x = None
        self._at = None
        self._lc = None

    def __setitem__(self, index: Any, value: Any) -> None:
        self._note()
        list.__setitem__(self, index, value)

    def __delitem__(self, index: Any) -> None:
        self._note()
        list.__delitem__(self, index)

    def __iadd__(self, other: Any) -> CommentedSeq:
        self._note()
        list.extend(self, other)
        return self

    def __imul__(self, n: Any) -> CommentedSeq:
        self._note()
        list.__imul__(self, n)
        return self

    def append(self, value: Any) -> None:
        self._note()
        list.append(self, value)

    def clear(self) -> None:
        self._note()
        list.clear(self)

    def extend(self, values: Any) -> None:
        self._note()
        list.extend(self, values)

    def insert(self, index: int, value: Any) -> None:
        self._note()
        list.insert(self, index, value)

    def pop(self, *index: Any) -> Any:
        self._note()
        return list.pop(self, *index)

    def remove(self, value: Any) -> None:
        self._note()
        list.remove(self, value)

    def reverse(self) -> None:
        self._note()
        list.reverse(self)

    def sort(self, *, key: Any = None, reverse: bool = False) -> None:
        self._note()
        list.sort(self, key=key, reverse=reverse)

    def copy(self) -> CommentedSeq:
        new = CommentedSeq(self)
        new._x = self._x
        return new

    __copy__ = copy

    def __deepcopy__(self, memo: dict) -> CommentedSeq:
        new = CommentedSeq()
        memo[id(self)] = new
        list.extend(new, [deepcopy(v, memo) for v in list.__iter__(self)])
        new._x = self._x
        new._src = self._src
        new._d = self._d
        new._at = self._at
        return new

    def __reduce__(self) -> Any:
        return (CommentedSeq, (list(self),))
