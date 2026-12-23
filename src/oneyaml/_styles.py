"""How a value should be written: style wrappers for edits and dumps.

``doc["script"] = oneyaml.Literal("make\\ntest\\n")`` writes a ``|`` block; ``Flow([80, 443])``
writes ``[80, 443]``. A wrapper only chooses the layout: the value read back is exactly the one
inside it. A style that cannot hold the value where it goes gives way to the nearest one that
can (a block scalar inside a flow collection becomes double-quoted, say).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from ._types import Tagged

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


# ---- the styles as the native engine takes them ------------------------------------------------
# The engine is given the plain value and, beside it, the style of each node that asks for one,
# named by its path inside the value.

# Path steps in all of one request. Past it (hints at every level of a very deep value) the
# paths would cost more than the edit itself.
_PATH_STEPS = 100_000


def _segment(key: Any, mapping: dict) -> str | int | None:
    """The path step that names ``key`` in ``mapping``, or None when no step names just it."""
    if isinstance(key, str):
        return str.__str__(key)
    if key is None:
        name = "null"
    elif isinstance(key, bool):
        name = "true" if key else "false"
    elif isinstance(key, int):
        if 0 <= key < 1 << 63:
            return key
        if key < -(1 << 63) or key > 0:
            return None
        name = str(key)
    elif isinstance(key, float):
        text = {"inf": ".inf", "-inf": "-.inf", "nan": ".nan"}
        name = text.get(repr(key), repr(key))
    else:
        return None
    return None if name in mapping else name  # a string key of that text would be found first


def style_rules(value: Any) -> list[tuple[list, str]] | None:
    """``(path, hint)`` for each node of the prepared ``value`` that carries a style, or None
    when one of them cannot be named by a path. No recursion."""
    rules: list[tuple[list, str]] = []
    steps = 0
    # (node, its place as (the place above, step) or (), inside a flow collection)
    stack: list[tuple[Any, tuple | None, bool]] = [(value, (), False)]
    while stack:
        node, place, flow = stack.pop()
        if isinstance(node, Tagged):  # a path, and the style of the value, go through a tag
            node = node.value
        kind = type(node)
        if kind is StyledStr or kind is StyledDict or kind is StyledList:
            hint = node.hint
            # Inside a flow collection every collection is written in flow style anyway.
            if not (flow and hint in "fb"):
                path: list = []
                at = place
                while at:
                    at, step = at
                    path.append(step)
                steps += len(path) + 1
                if place is None or steps > _PATH_STEPS:
                    return None
                path.reverse()
                rules.append((path, hint))
                flow = flow or hint == "f"
        if isinstance(node, dict):
            children: Any = node.items()
        elif isinstance(node, list):
            children = enumerate(node)
        else:
            continue
        for key, child in children:
            if isinstance(child, (dict, list, Tagged, StyledStr)):
                if place is not None:
                    step = _segment(key, node) if isinstance(node, dict) else key
                    below = None if step is None else (place, step)
                else:
                    below = None
                stack.append((child, below, flow))
    return rules


def rendered_bound(value: Any, size: int) -> int:
    """More bytes than any writing of the prepared ``value`` into a document of ``size`` bytes can
    take: every line indented as far as that document could make it, every character escaped."""
    lines = chars = deepest = 0
    stack: list[tuple[Any, int]] = [(value, 1)]
    while stack:
        node, level = stack.pop()
        lines += 1
        deepest = max(deepest, level)
        if isinstance(node, Tagged):
            chars += len(node.tag)
            node = node.value
        if isinstance(node, str):
            lines += node.count("\\n")
            chars += len(node)
        elif isinstance(node, (list, tuple)):
            stack.extend((child, level + 1) for child in node)
        elif hasattr(node, "items"):
            for key, child in node.items():
                stack.append((key, level + 1))
                stack.append((child, level + 1))
        elif isinstance(node, bytes):
            chars += 2 * len(node)
        elif isinstance(node, int):
            chars += node.bit_length() // 3 + 2
        else:
            chars += 32
    return 12 * chars + lines * (size * (deepest + 1) + 16)
