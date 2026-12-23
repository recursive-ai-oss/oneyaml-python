"""The settings of ``YAML()`` that are not the layout of data written from scratch: the ones this
library does not provide, which refuse a value rather than ignore it, and the ones that add to
what an edited stream already says."""

from __future__ import annotations

import contextlib
import re
from typing import Any

from ... import Limits, loads_all
from ..._pure._parser import DOC_END, DOC_START, SCALAR, parse_events
from .comments import CommentedMap, CommentedSeq, MergedMap

# Setting -> the values that ask for nothing more than what is done anyway.
_ONLY: dict[str, tuple] = {
    "allow_unicode": (True,),
    "boolean_representation": (None, ["false", "true"]),
    "brace_single_entry_mapping_in_flow_sequence": (False,),
    "canonical": (None, False),
    "comment_handling": (None,),
    "compact_seq_map": (None, True),
    "compact_seq_seq": (None, True),
    "default_style": (None,),
    "line_break": (None, "\n"),
    "old_indent": (None,),
    "prefix_colon": (None, ""),
    "scalar_after_indicator": (None,),
    "tags": (None, {}),
    "top_level_colon_align": (None, False),
    "version": (None, (1, 2), [1, 2], "1.2"),
}
# The classes ruamel.yaml lets a program replace.
_PARTS = frozenset(
    {
        "Composer",
        "Constructor",
        "Emitter",
        "Parser",
        "Reader",
        "Representer",
        "Resolver",
        "Scanner",
        "Serializer",
    }
)


def check_setting(name: str, value: Any) -> None:
    """``NotImplementedError`` for a setting that would otherwise change nothing."""
    allowed = _ONLY.get(name)
    if name in _PARTS or (allowed is not None and value not in allowed):
        raise NotImplementedError(
            f"YAML().{name} = {value!r} is not supported by oneyaml.compat.ruamel"
        )


def key_sorted(value: Any) -> Any:
    """``value`` with the keys of every mapping in order, as ruamel.yaml's safe dumper writes
    them. Keys that cannot be compared keep their order."""
    made: dict[int, Any] = {}
    todo: list[tuple[Any, Any]] = []

    def copy(node: Any) -> Any:
        if not isinstance(node, (dict, list)):
            return node
        new = made.get(id(node))
        if new is None:
            if isinstance(node, dict):
                plain = type(node) is MergedMap or not isinstance(node, CommentedMap)
                new = {} if plain else CommentedMap()
            else:
                new = CommentedSeq() if isinstance(node, CommentedSeq) else []
            if isinstance(new, (CommentedMap, CommentedSeq)):
                new._x = node._x
            made[id(node)] = new
            todo.append((node, new))
        return new

    root = copy(value)
    while todo:
        node, new = todo.pop()
        if isinstance(new, dict):
            items = list(node.items())
            with contextlib.suppress(TypeError):
                items.sort()
            for k, v in items:
                dict.__setitem__(new, k, copy(v))
        else:
            list.extend(new, [copy(v) for v in node])
    return root


# The header of a block scalar: its indicator, then indentation and chomping in either order.
_HEADER = re.compile(r"([|>])([0-9]?)[-+]?([0-9]?)")


def with_markers(text: str, start: bool, end: bool, version: bool) -> str:
    """The stream ``text`` with what ``explicit_start``, ``explicit_end`` and ``version`` ask
    for, added where it is missing: ``---`` above the first document and its comments, ``...``
    after every document."""
    bom = "\ufeff" if text.startswith("\ufeff") else ""
    text = text[len(bom) :]
    events = parse_events(text)
    starts = [e for e in events if e[0] == DOC_START]
    if not starts:
        return bom + text
    ends = [e for e in events if e[0] == DOC_END]
    newline = "\r\n" if "\r\n" in text else "\n"
    if end:
        for i in range(len(ends) - 1, -1, -1):
            if ends[i][3]:
                continue
            at = starts[i + 1][1] if i + 1 < len(starts) else len(text)
            head, tail = text[:at], text[at:]
            if head and head[-1] not in "\r\n":
                head = _closed(head) + newline
            text = f"{head}...{newline}{tail}"
    head = ""
    if version and not text.startswith("%YAML") and "\n%YAML" not in text[: starts[0][1]]:
        head = f"%YAML 1.2{newline}"
    if (start or head) and not starts[0][3]:
        head += f"---{newline}"
    return bom + head + text


def _closed(text: str) -> str:
    """``text``, which has no final line break and is about to get one: a block scalar at its end
    would take the break into its value, unless its header says to strip it."""

    def read(t: str) -> str:
        return repr(list(loads_all(t, limits=Limits.none())))  # repr: a NaN equals itself

    if read(text) == read(text + "\n"):
        return text
    scalars = [e for e in parse_events(text) if e[0] == SCALAR]
    header = _HEADER.search(text, scalars[-1][2])
    assert header is not None
    kept = header[1] + header[2] + header[3] + "-"
    return text[: header.start()] + kept + text[header.end() :]
