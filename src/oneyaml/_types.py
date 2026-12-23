"""Value types that loading produces besides the builtin ones."""

from __future__ import annotations

import sys
from collections.abc import Iterator, Mapping
from typing import Any

__all__ = ["FrozenMapping", "Tagged"]


class Tagged:
    """A node whose tag the Core schema does not resolve, kept as it was written.

    ``tag`` is the full tag (``"!color"``, ``"tag:example.com,2024:point"``) and ``value`` the
    node's content: the text for a scalar, a list or dict for a collection. Nothing is ever
    constructed from a tag.
    """

    __slots__ = ("_hash", "tag", "value")
    tag: str
    value: Any
    _hash: int | None

    def __init__(self, tag: str, value: Any) -> None:
        object.__setattr__(self, "tag", tag)
        object.__setattr__(self, "value", value)
        # Hashed once, here, from the value's own stored hash: hashing a deeply nested key later
        # would otherwise recurse once per level. A list or dict makes the node unhashable, as
        # it would be without the cache; they are looked at first because raising and catching
        # an exception is several times dearer than the check.
        t = type(value)
        if t is list or t is dict:
            h = None
        else:
            try:
                h = hash((tag, value))
            except TypeError:
                h = None
        object.__setattr__(self, "_hash", h)

    def __setattr__(self, name, value):
        raise AttributeError("Tagged is immutable")

    def __eq__(self, other):
        if not isinstance(other, Tagged):
            return NotImplemented
        return _same(self, other)

    def __hash__(self):
        if self._hash is None:
            raise TypeError(f"unhashable type: 'Tagged' holding {type(self.value).__name__}")
        return self._hash

    def __repr__(self):
        return f"Tagged({self.tag!r}, {self.value!r})"

    def __reduce__(self):
        return (Tagged, tagged_parts(self))


class FrozenMapping(Mapping):
    """A read-only, hashable mapping: what a YAML mapping becomes when it is a mapping key."""

    __slots__ = ("_hash", "_items")

    def __init__(self, items: Mapping | None = None) -> None:
        # The dict is taken over, not copied: the loader hands over one it has just built.
        self._items = items if type(items) is dict else dict(items or {})
        # Hashed once, here, from the children's stored hashes, so hashing never recurses. The
        # entries' hashes are sorted rather than put in a set, which entries chosen to collide
        # would make quadratic.
        try:
            self._hash: int | None = hash(tuple(sorted(map(hash, self._items.items()))))
        except TypeError:
            self._hash = None

    def __getitem__(self, key):
        return self._items[key]

    def __iter__(self) -> Iterator:
        return iter(self._items)

    def __len__(self) -> int:
        return len(self._items)

    def __contains__(self, key) -> bool:
        return key in self._items

    def __eq__(self, other):
        if isinstance(other, FrozenMapping):
            return _same(self, other)
        if isinstance(other, Mapping):
            return dict(self._items) == dict(other.items())
        return NotImplemented

    def __hash__(self) -> int:
        if self._hash is None:
            raise TypeError("unhashable type: 'FrozenMapping' holding a list or dict")
        return self._hash

    def __repr__(self):
        return f"FrozenMapping({self._items!r})"

    def __reduce__(self):
        return (FrozenMapping, (frozen_entries(self),))


class WideFloat(float):
    """A float with more range or precision than a double holds (``1e400``, ``1e-400``), as a
    mapping key.

    As a double it is ``inf``, ``-inf`` or zero, but it is its own key: ``1e400``, ``2e400`` and
    ``.inf`` are three keys of one mapping. It therefore equals only the same number, and
    ``exact`` holds that number in scientific notation, which is how it is written back.
    """

    __slots__ = ("exact",)
    exact: str

    def __new__(cls, value: float, text: str) -> WideFloat:
        self = float.__new__(cls, value)
        self.exact = _scientific(text)
        return self

    def __eq__(self, other: object) -> bool:
        return type(other) is WideFloat and other.exact == self.exact

    def __ne__(self, other: object) -> bool:
        return not self.__eq__(other)

    def __hash__(self) -> int:
        return hash(self.exact)

    def __reduce__(self) -> tuple:
        return (WideFloat, (float.__float__(self), self.exact))


def _scientific(text: str) -> str:
    """A non-zero decimal number as ``d.ddde+n``, worked out on the text: the exponent may be
    past what any numeric type takes."""
    sign = "-" if text.startswith("-") else ""
    mantissa, _, exponent = text.lstrip("+-").lower().partition("e")
    whole, _, fraction = mantissa.partition(".")
    digits = (whole + fraction).lstrip("0")
    zeros = len(whole) + len(fraction) - len(digits)
    digits = digits.rstrip("0")
    power = big_int(exponent or "0") + len(whole) - 1 - zeros
    plus = "+" if power >= 0 else ""
    return f"{sign}{digits[0]}.{digits[1:] or '0'}e{plus}{int_text(power)}"


# The deepest a mapping key may nest.
_KEY_DEPTH = 200
_KEY_LEAVES = frozenset({str, int, float, bool, type(None), WideFloat})


def plain_key(key: Any) -> Any:
    """``key`` as the plain value it holds, a subclass of a key type read by its base value.

    Looking a key up hashes, compares and formats it, and a subclass may run any code in those
    methods; a document converts its keys with this before it takes its lock. Objects of other
    types are returned as they are, for the lookup to refuse."""
    if type(key) in _KEY_LEAVES:
        return key
    out: list[Any] = []
    # (value, None, depth) converts a value; (kind, count, depth) joins the last ``count``.
    work: list[tuple[Any, int | None, int]] = [(key, None, 0)]
    while work:
        x, count, depth = work.pop()
        if count is not None:
            parts = out[len(out) - count :]
            del out[len(out) - count :]
            if x is Tagged:
                out.append(Tagged(*parts))
            elif x is FrozenMapping or x is dict:
                out.append(x(dict(zip(parts[::2], parts[1::2], strict=True))))
            else:
                out.append(x(parts))
            continue
        t = type(x)
        if t in _KEY_LEAVES:
            out.append(x)
        elif issubclass(t, str):
            out.append(str.__add__(x, ""))
        elif issubclass(t, int):
            out.append(int.__add__(x, 0))
        elif issubclass(t, float):
            out.append(float.__mul__(x, 1.0))
        elif issubclass(t, (tuple, list, dict, FrozenMapping, Tagged)):
            if depth > _KEY_DEPTH:
                raise TypeError(f"a mapping key nests deeper than {_KEY_DEPTH} levels")
            kind: Any
            if issubclass(t, Tagged):
                kind, parts = Tagged, list(tagged_parts(x))
            elif issubclass(t, (dict, FrozenMapping)):
                kind = dict if issubclass(t, dict) else FrozenMapping
                entries = x if kind is dict else frozen_entries(x)
                parts = [part for entry in dict.items(entries) for part in entry]
            elif issubclass(t, tuple):
                kind, parts = tuple, list(tuple.__iter__(x))
            else:
                kind, parts = list, list(list.__iter__(x))
            work.append((kind, len(parts), depth))
            work.extend((part, None, depth + 1) for part in reversed(parts))
        else:
            out.append(x)
    return out[0]


_MISSING = object()


def tagged_parts(node: Tagged) -> tuple[Any, Any]:
    """The stored tag and value of a ``Tagged``, for the writers. One made without running
    ``__init__`` has neither, which is a ``TypeError`` like any other value that cannot be
    written."""
    try:
        slots = Tagged.__dict__
        return slots["tag"].__get__(node), slots["value"].__get__(node)
    except AttributeError:
        raise TypeError("a Tagged without a tag and a value is not YAML serializable") from None


def frozen_entries(mapping: FrozenMapping) -> dict:
    """The dict behind a ``FrozenMapping``, for the writers. A ``TypeError`` when the slot is
    unset or no longer holds a dict."""
    try:
        items = FrozenMapping.__dict__["_items"].__get__(mapping)
    except AttributeError:
        items = None
    if not isinstance(items, dict):
        raise TypeError("a FrozenMapping without a dict of entries is not YAML serializable")
    return items


def _same(a: Any, b: Any) -> bool:
    """Whether two loaded values are equal, compared with an explicit stack.

    Keys that are equal have to be compared in full (a mapping finds a key by equality), and a
    key may nest a few hundred levels; comparing it by recursion through ``__eq__`` would run
    out of Python frames for a caller that is already deep. Stored hashes settle most unequal
    pairs at once.
    """
    work = [(a, b)]
    pop = work.pop
    push = work.append
    while work:
        x, y = pop()
        if x is y:
            continue
        tx = type(x)
        if tx is Tagged:
            if type(y) is not Tagged or x.tag != y.tag:
                return False
            hx, hy = x._hash, y._hash
            if hx is not None and hy is not None and hx != hy:
                return False
            push((x.value, y.value))
        elif tx is FrozenMapping:
            if type(y) is not FrozenMapping:
                return False
            hx, hy = x._hash, y._hash
            if hx is not None and hy is not None and hx != hy:
                return False
            xi, yi = x._items, y._items
            if len(xi) != len(yi):
                return False
            for key, value in xi.items():
                # One lookup per key: each lookup may compare a nested key in full, so a
                # second one (membership, then indexing) doubles the work at every level.
                other = yi.get(key, _MISSING)
                if other is _MISSING:
                    return False
                push((value, other))
        elif tx is tuple:
            if type(y) is not tuple or len(x) != len(y):
                return False
            work.extend(zip(x, y, strict=True))
        elif x != y:
            return False
    return True


class _Budget(ValueError):
    """Raised by freeze when the expansion is larger than allowed."""


def freeze(obj: Any, max_nodes: int, max_bytes: int) -> tuple[Any, int, int]:
    """Copy ``obj`` into hashable form: lists become tuples, dicts ``FrozenMapping``.

    Used by the loader when an alias to a collection is a mapping key. Returns the frozen value
    and the nodes and bytes of text it had to copy; raises ``_Budget`` past either bound. Walks
    with an explicit stack, so nesting depth never matters.
    """
    nodes = 0
    size = 0
    # Post-order: a work item is (value, state). State None = visit; otherwise the parts to join.
    out: list[Any] = []
    work: list[Any] = [(obj, None)]
    while work:
        item, state = work.pop()
        if state is None:
            nodes += 1
            if nodes > max_nodes:
                raise _Budget("alias expansion exceeds the node limit")
            t = type(item)
            if t is list or t is tuple:
                work.append((item, ("seq", len(item))))
                work.extend((child, None) for child in reversed(item))
            elif t is dict:
                keys = list(item)
                work.append((item, ("map", keys)))
                work.extend((item[k], None) for k in reversed(keys))
            elif t is set or t is frozenset:
                work.append((item, ("set", len(item))))
                work.extend((child, None) for child in item)
            elif t is Tagged:
                work.append((item, ("tag", None)))
                work.append((item.value, None))
            elif t is FrozenMapping:
                work.append((item, ("map", list(item._items))))
                work.extend((item._items[k], None) for k in reversed(list(item._items)))
            else:
                if t is str or t is bytes:
                    size += len(item)
                    if size > max_bytes:
                        raise _Budget("alias expansion exceeds the byte limit")
                out.append(item)
        else:
            kind, extra = state
            if kind == "seq":
                parts = out[len(out) - extra :]
                del out[len(out) - extra :]
                out.append(tuple(parts))
            elif kind == "set":
                parts = out[len(out) - extra :]
                del out[len(out) - extra :]
                out.append(frozenset(parts))
            elif kind == "map":
                n = len(extra)
                parts = out[len(out) - n :]
                del out[len(out) - n :]
                out.append(FrozenMapping(dict(zip(extra, parts, strict=True))))
            else:
                out.append(Tagged(item.tag, out.pop()))
    return out[0], nodes, size


def big_int(text: str) -> int:
    """Convert a decimal integer too long for ``int(text)`` under CPython's digit cap."""
    sign = -1 if text.startswith("-") else 1
    digits = text.lstrip("+-")
    # Pieces no longer than the shortest cap CPython allows (and so under whatever cap is set);
    # join them in base 10**step.
    step = sys.int_info.str_digits_check_threshold
    head = len(digits) % step
    chunks = [digits[:head]] if head else []
    chunks += [digits[i : i + step] for i in range(head, len(digits), step)]
    # Join neighbours in rounds, so that the big multiplications are between numbers of about the
    # same size (subquadratic); adding one piece at a time to a growing number is quadratic.
    values = [int(chunk) for chunk in chunks] or [0]
    base = 10**step
    while len(values) > 1:
        if len(values) & 1:
            values.insert(0, 0)
        values = [hi * base + lo for hi, lo in zip(values[::2], values[1::2], strict=True)]
        base *= base
    return sign * values[0]


def int_text(value: int) -> str:
    """Decimal text of an integer with more digits than ``str`` converts under the interpreter's
    cap on integer-string conversion.

    Splits the number in halves by powers of ten until the pieces are short enough for ``str``.
    (``Decimal`` is not an answer: it skips the cap on CPython, but PyPy's converts through
    ``str`` and hits the cap too.)
    """
    step = sys.int_info.str_digits_check_threshold  # the shortest cap any setting allows
    n = abs(value)
    powers = [10**step]
    while powers[-1] <= n:
        powers.append(powers[-1] * powers[-1])

    # Depth is the log of the digit count, so this recursion follows the integer's size and
    # never the input's nesting.
    def conv(n: int, k: int, pad: bool) -> str:
        if k < 0:
            text = str(n)
            return text.zfill(step) if pad else text
        hi, lo = divmod(n, powers[k])
        if hi == 0 and not pad:
            return conv(lo, k - 1, False)
        return conv(hi, k - 1, pad) + conv(lo, k - 1, True)

    text = conv(n, len(powers) - 1, False)
    return "-" + text if value < 0 else text
