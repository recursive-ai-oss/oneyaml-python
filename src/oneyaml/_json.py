"""The JSON text of a patch, read by ``json.loads``.

The document's own limits are applied to what the patch writes; only the size of the text is
checked here, and the digits of its integers.

``json.loads`` recurses, and how deep it gets depends on the interpreter and on the caller's
stack. A text it gives up on is read again without recursion, so neither decides the result.
"""

from __future__ import annotations

import json
import re
from typing import Any, NoReturn

from ._errors import PatchError
from ._limits import Limits


def _refuse(message: str, category: str = "patch-invalid") -> NoReturn:
    raise PatchError(message, category=category)


def _constant(name: str) -> NoReturn:
    _refuse(f"the patch text is not JSON: {name} is not a JSON number")


def _members(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    found = dict(pairs)
    if len(found) != len(pairs):  # json.loads would keep the last one without a word
        _refuse("the patch text has a member name twice in one object")
    return found


_TOKEN = re.compile(r"[^ \t\n\r]")

# Deeper than ``json.loads`` reads anywhere, and than any depth limit in ordinary use: with no
# depth limit it keeps a text of nothing but brackets from taking gigabytes.
_DEEPEST = 100_000


def _skip(text: str, at: int) -> int:
    """Where the next token begins at or after ``at``; the end of the text if there is none."""
    found = _TOKEN.search(text, at)
    return len(text) if found is None else found.start()


def _read_deep(text: str | bytes, deepest: int, **hooks: Any) -> Any:
    """What ``json.loads(text, **hooks)`` gives, with the open containers on a list."""
    if not isinstance(text, str):
        text = text.decode(json.detect_encoding(text), "surrogatepass")
    members = hooks.pop("object_pairs_hook")
    scalar = json.JSONDecoder(**hooks).raw_decode  # strings, numbers and constants

    def fail(message: str, at: int) -> NoReturn:
        raise json.JSONDecodeError(message, text, at)

    def key(at: int) -> tuple[str, int]:
        if text[at : at + 1] != '"':
            fail("Expecting property name enclosed in double quotes", at)
        name, at = scalar(text, at)
        at = _skip(text, at)
        if text[at : at + 1] != ":":
            fail("Expecting ':' delimiter", at)
        return name, _skip(text, at + 1)

    # For each open container: what it holds so far, the name waiting for its value (objects).
    stack: list[list[Any]] = []
    at = _skip(text, 0)
    while True:
        opening = text[at : at + 1]
        if opening == "[" or opening == "{":
            if len(stack) >= deepest:
                _refuse("the patch text is nested too deeply", "limit")
            at = _skip(text, at + 1)
            if text[at : at + 1] != ("]" if opening == "[" else "}"):
                name = None
                if opening == "{":
                    name, at = key(at)
                stack.append([[], name])
                continue
            value: Any = [] if opening == "[" else members([])
            at += 1
        else:
            value, at = scalar(text, at)
        # ``value`` is complete: put it in place, and close every container that ends here.
        while stack:
            held, name = frame = stack[-1]
            held.append(value if name is None else (name, value))
            at = _skip(text, at)
            mark = text[at : at + 1]
            if mark == ",":
                at = _skip(text, at + 1)
                if name is not None:
                    frame[1], at = key(at)
                break
            if mark != ("]" if name is None else "}"):
                fail("Expecting ',' delimiter", at)
            stack.pop()
            value = held if name is None else members(held)
            at += 1
        else:
            at = _skip(text, at)
            if at != len(text):
                fail("Extra data", at)
            return value


def read_json(data: str | bytes | bytearray | memoryview, limits: Limits) -> Any:
    """The value ``data`` holds, or a :class:`PatchError`."""
    text = str.__str__(data) if isinstance(data, str) else memoryview(data).tobytes()
    most = limits.input_size
    if most is not None:
        raw = text.encode("utf-8", "surrogatepass") if isinstance(text, str) else text
        if len(raw) > most:
            _refuse(f"the patch text is longer than {most} bytes (input_size)", "limit")
    if isinstance(text, str):
        text = text.removeprefix("\ufeff")
    digits = limits.int_digits

    def integer(token: str) -> int:
        if digits is not None and len(token.lstrip("-")) > digits:
            _refuse(f"an integer in the patch text has more than {digits} digits", "limit")
        return int(token)

    hooks: dict[str, Any] = {
        "parse_int": integer,
        "parse_constant": _constant,
        "object_pairs_hook": _members,
    }
    try:
        try:
            return json.loads(text, **hooks)
        except RecursionError:
            depth = limits.depth
            most = _DEEPEST if depth is None else max(depth + 2, _DEEPEST)
            return _read_deep(text, most, **hooks)
    except PatchError:
        raise
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        _refuse(f"the patch text is not JSON: {exc}")
    except ValueError as exc:  # CPython's cap on the digits of an integer
        _refuse(f"an integer in the patch text has too many digits: {exc}", "limit")
