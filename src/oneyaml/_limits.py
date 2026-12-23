"""Resource limits for reading untrusted input."""

from __future__ import annotations

from typing import Any, TypeAlias

__all__ = ["Limits"]

_MIB = 1024 * 1024
# Stands for "no limit" when the limits are handed to the native module.
_NONE = (1 << 64) - 1

# A fixed amount, ``(factor, floor)`` for ``max(factor x measured size, floor)``, or None.
Budget: TypeAlias = "int | tuple[int, int] | None"


# Marks a field that ``replace`` leaves as it is (None already means "no limit").
_KEEP: Any = object()


def shared_budget_message(field: str) -> str:
    """The refusal when the documents of a stream run out of their common alias budget."""
    return (
        "the documents of the stream share one alias budget and together go past it: raise "
        f"{field} with Limits.replace(...), or set alias_per_stream=False for a budget per document"
    )


def _pair(value: Budget) -> tuple[int, int]:
    """Alias budgets as (factor, floor); a disabled budget is (0, no limit)."""
    if value is None:
        return 0, _NONE
    if isinstance(value, tuple):
        factor, floor = value
        return int(factor), int(floor)
    return 0, int(value)


class Limits:
    """Immutable resource limits; ``Limits()`` holds the defaults.

    Every field is a number, or None for no limit.

    Args:
        depth: nesting of collections; an alias to a collection counts at the depth it is used.
        alias_nodes: nodes that aliases may stand for in one document. An alias shares the
            object it names, but is charged what a copy would hold, so what a small input
            can expand to is bounded. An int, or ``(factor, floor)`` for
            ``max(factor x nodes of the document, floor)``.
        alias_bytes: the same for bytes of text: scalar values, tags and anchor names; an int, or
            ``(factor, floor)`` of the bytes of the document read so far. A tag written with a
            ``%TAG`` handle is also charged here, written out, each time it is read.
            Each document has this budget, and a call that
            returns a whole stream also holds the tags of all its documents to one budget of
            the same size over the bytes of the stream read so far.
        input_size: bytes of input (after decoding to UTF-8).
        scalar_size: bytes in one scalar value.
        documents: documents in a stream.
        int_digits: decimal digits of an integer read from text (CPython's own default).
        key_collisions: how many occupied slots Python's hash table may pass for a key, on
            average, while a mapping or set is built. It applies to mappings with more than 256
            keys that are not all strings, the average taken over at least 1,024 keys. Numbers
            hash the same in every process, so keys chosen to collide can make a load take
            hours; ordinary keys pass a handful of slots, and the worst regular patterns (ids in
            high bits) under 100. Off by default; :meth:`untrusted` sets 128.
        alias_per_stream: what ``alias_nodes`` and ``alias_bytes`` count over. False: each
            document on its own. True: a call that returns a whole stream also holds all its
            documents together to one such budget, over what has been read of the stream. Off by
            default; :meth:`untrusted` turns it on.

    Use :meth:`untrusted` for input you do not control and :meth:`none` to turn everything off.
    Compat modules never loosen these.
    """

    __slots__ = (
        "_native",
        "alias_bytes",
        "alias_nodes",
        "alias_per_stream",
        "depth",
        "documents",
        "input_size",
        "int_digits",
        "key_collisions",
        "scalar_size",
    )

    depth: int | None
    alias_nodes: Budget
    alias_bytes: Budget
    input_size: int | None
    scalar_size: int | None
    documents: int | None
    int_digits: int | None
    key_collisions: int | None
    _native: tuple[int, ...]
    alias_per_stream: bool

    def __init__(
        self,
        *,
        depth: int | None = 10_000,
        alias_nodes: Budget = (10, 1_000_000),
        alias_bytes: Budget = (10, 64 * _MIB),
        input_size: int | None = None,
        scalar_size: int | None = None,
        documents: int | None = None,
        int_digits: int | None = 4300,
        key_collisions: int | None = None,
        alias_per_stream: bool = False,
    ) -> None:
        if not isinstance(alias_per_stream, bool):
            raise TypeError(f"alias_per_stream must be a bool, not {alias_per_stream!r}")
        for name, value in (
            ("depth", depth),
            ("input_size", input_size),
            ("scalar_size", scalar_size),
            ("documents", documents),
            ("int_digits", int_digits),
            ("key_collisions", key_collisions),
        ):
            _check(name, value)
        for name, budget in (("alias_nodes", alias_nodes), ("alias_bytes", alias_bytes)):
            for part in budget if isinstance(budget, tuple) else (budget,):
                _check(name, part)
        values = {
            "depth": depth,
            "alias_nodes": alias_nodes,
            "alias_bytes": alias_bytes,
            "input_size": input_size,
            "scalar_size": scalar_size,
            "documents": documents,
            "int_digits": int_digits,
            "key_collisions": key_collisions,
        }
        for name, field in values.items():
            object.__setattr__(self, name, field)
        object.__setattr__(self, "alias_per_stream", alias_per_stream)
        nf, nfloor = _pair(alias_nodes)
        bf, bfloor = _pair(alias_bytes)

        def none(v: int | None) -> int:
            return _NONE if v is None else v

        # The tuple the native module reads, built once.
        object.__setattr__(
            self,
            "_native",
            (
                none(depth),
                nf,
                nfloor,
                bf,
                bfloor,
                none(input_size),
                none(scalar_size),
                none(documents),
                none(int_digits),
            ),  # fmt: skip
        )

    @classmethod
    def untrusted(cls) -> Limits:
        """Tighter limits for input from the network or other untrusted sources."""
        return cls(
            depth=1_000,
            alias_nodes=(2, 100_000),
            alias_bytes=(2, 8 * _MIB),
            input_size=64 * _MIB,
            scalar_size=16 * _MIB,
            documents=10_000,
            key_collisions=128,
            alias_per_stream=True,
        )

    @classmethod
    def none(cls) -> Limits:
        """No limits at all. Only for input you trust completely."""
        unset: dict[str, Any] = {name: None for name in cls._FIELDS if name != "alias_per_stream"}
        return cls(**unset)

    def replace(
        self,
        *,
        depth: int | None = _KEEP,
        alias_nodes: Budget = _KEEP,
        alias_bytes: Budget = _KEEP,
        input_size: int | None = _KEEP,
        scalar_size: int | None = _KEEP,
        documents: int | None = _KEEP,
        int_digits: int | None = _KEEP,
        key_collisions: int | None = _KEEP,
        alias_per_stream: bool = _KEEP,
    ) -> Limits:
        """A copy with the fields you name changed; the others keep their values."""
        changes = {
            "depth": depth,
            "alias_nodes": alias_nodes,
            "alias_bytes": alias_bytes,
            "input_size": input_size,
            "scalar_size": scalar_size,
            "documents": documents,
            "int_digits": int_digits,
            "key_collisions": key_collisions,
            "alias_per_stream": alias_per_stream,
        }
        fields: dict[str, Any] = {name: getattr(self, name) for name in self._FIELDS}
        fields.update({k: v for k, v in changes.items() if v is not _KEEP})
        return Limits(**fields)

    # ``copy.replace`` (Python 3.13 on) calls this.
    __replace__ = replace

    _FIELDS = (
        "depth",
        "alias_nodes",
        "alias_bytes",
        "input_size",
        "scalar_size",
        "documents",
        "int_digits",
        "key_collisions",
        "alias_per_stream",
    )

    def __setattr__(self, name, value):
        raise AttributeError("Limits is immutable; use replace()")

    def __reduce__(self):
        return (_rebuild, tuple(getattr(self, n) for n in self._FIELDS))

    def __eq__(self, other):
        if not isinstance(other, Limits):
            return NotImplemented
        return (self._native, self.key_collisions, self.alias_per_stream) == (
            other._native,
            other.key_collisions,
            other.alias_per_stream,
        )

    def __hash__(self):
        return hash((self._native, self.key_collisions, self.alias_per_stream))

    def __repr__(self):
        fields = ", ".join(f"{n}={getattr(self, n)!r}" for n in self._FIELDS)
        return f"Limits({fields})"


def _rebuild(*fields) -> Limits:
    return Limits(**dict(zip(Limits._FIELDS, fields, strict=True)))


def _check(name: str, value: object) -> None:
    if value is None:
        return
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"limit {name} must be an int or None, not {type(value).__name__}")
    if value < 0:
        raise ValueError(f"limit {name} must not be negative")
    if value >= _NONE:
        raise ValueError(f"limit {name} is too large; use None for no limit")
