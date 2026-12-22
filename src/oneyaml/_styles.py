"""How a value should be written: style wrappers for edits and dumps.

``doc["script"] = oneyaml.Literal("make\\ntest\\n")`` writes a ``|`` block; ``Flow([80, 443])``
writes ``[80, 443]``. A wrapper only chooses the layout: the value read back is exactly the one
inside it. A style that cannot hold the value where it goes gives way to the nearest one that
can (a block scalar inside a flow collection becomes double-quoted, say).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

__all__ = [
    "Block",
    "DoubleQuoted",
    "Flow",
    "Folded",
    "Literal",
    "Plain",
    "SingleQuoted",
]


class Wrapper:
    """A value together with the style to write it in."""

    __slots__ = ("value",)
    __hash__ = None  # type: ignore[assignment]  # a wrapper is never a mapping key
    hint = ""  # the writers' name for the style

    value: Any

    def __init__(self, value: Any) -> None:
        object.__setattr__(self, "value", value)

    def __setattr__(self, name: str, value: Any) -> None:
        raise AttributeError(f"{type(self).__name__} is immutable")

    def __eq__(self, other: object) -> bool:
        if type(other) is not type(self):
            return NotImplemented
        return self.value == other.value  # type: ignore[attr-defined]

    def __repr__(self) -> str:
        return f"{type(self).__name__}({self.value!r})"

    def __reduce__(self) -> Any:
        return (type(self), (self.value,))


class _Text(Wrapper):
    __slots__ = ()

    def __init__(self, value: str) -> None:
        if not isinstance(value, str):
            raise TypeError(f"{type(self).__name__} takes a str, not {type(value).__name__}")
        super().__init__(value)


class Literal(_Text):
    """A literal (``|``) block scalar."""

    __slots__ = ()
    hint = "|"


class Folded(_Text):
    """A folded (``>``) block scalar."""

    __slots__ = ()
    hint = ">"


class SingleQuoted(_Text):
    """A single-quoted scalar."""

    __slots__ = ()
    hint = "'"


class DoubleQuoted(_Text):
    """A double-quoted scalar."""

    __slots__ = ()
    hint = '"'


class Plain(_Text):
    """A plain (unquoted) scalar, where the text reads back as itself without quotes."""

    __slots__ = ()
    hint = ":"


class _Collection(Wrapper):
    __slots__ = ()

    def __init__(self, value: Any) -> None:
        if isinstance(value, (str, bytes, bytearray, memoryview)) or not isinstance(
            value, (Mapping, Sequence)
        ):
            raise TypeError(
                f"{type(self).__name__} takes a mapping or a sequence, not {type(value).__name__}"
            )
        super().__init__(value)


class Flow(_Collection):
    """A collection in flow style (``[...]`` or ``{...}``), with all it holds."""

    __slots__ = ()
    hint = "f"


class Block(_Collection):
    """A collection in block style, where it is not inside a flow collection."""

    __slots__ = ()
    hint = "b"


# ---- the prepared form -----------------------------------------------------------------------
# Inside the writers a hinted value is a subclass of the type it stands for, carrying the hint,
# so everything that handles strings, dicts and lists handles it too.


class StyledStr(str):
    __slots__ = ("hint",)
    hint: str


class StyledDict(dict):
    __slots__ = ("hint",)
    hint: str


class StyledList(list):
    __slots__ = ("hint",)
    hint: str


def styled(value: Any, hint: str) -> Any:
    """``value`` (a ``str``, ``dict`` or ``list``) carrying ``hint``; anything else unchanged."""
    if isinstance(value, str):
        out: Any = StyledStr(value)
    elif isinstance(value, dict):
        out = StyledDict(value)
    elif isinstance(value, list):
        out = StyledList(value)
    else:
        return value
    out.hint = hint
    return out


_NAMES = frozenset(__all__)
# How the backends' converters and writers name a type they do not know.
_REFUSALS = (
    ("cannot represent an object of type ", " in YAML"),
    ("Object of type ", " is not YAML serializable"),
)


def refused_wrapper(exc: TypeError) -> bool:
    """Whether a backend's ``TypeError`` is about meeting a style wrapper."""
    message = str(exc)
    return any(
        message.startswith(before)
        and message.endswith(after)
        and message[len(before) : -len(after)] in _NAMES
        for before, after in _REFUSALS
    )
