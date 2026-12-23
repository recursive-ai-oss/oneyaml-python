"""The JSON text of a patch.

Not ``json.loads``: its recursion follows the nesting of the input, and the document's limits
apply to a patch as to any input. Strings are read by the standard library's own scanner.
"""

from __future__ import annotations

import json
import re
from json.decoder import scanstring  # type: ignore[attr-defined]
from typing import Any, NoReturn

from ._errors import PatchError, make_error
from ._limits import Limits
from ._types import big_int

_SPACE = re.compile(r"[^ \t\r\n]").search
_NUMBER = re.compile(r"-?(?:0|[1-9][0-9]*)(\.[0-9]+)?([eE][+-]?[0-9]+)?").match
_SURROGATE = re.compile("[\ud800-\udfff]").search
_WORDS = {"t": ("true", True), "f": ("false", False), "n": ("null", None)}


def _skip(text: str, at: int) -> int:
    """The offset of the next character that is not white space."""
    found = _SPACE(text, at)
    return len(text) if found is None else found.start()


def _refuse(message: str, category: str = "patch-invalid") -> NoReturn:
    raise PatchError(message, category=category)


def _bad(text: str, at: int, what: str) -> NoReturn:
    line = text.count("\n", 0, at) + 1
    column = at - text.rfind("\n", 0, at)
    _refuse(f"the patch text is not JSON: {what} at line {line}, column {column}")


def read_json(data: str | bytes | bytearray | memoryview, limits: Limits) -> Any:
    """The value ``data`` holds, or a :class:`PatchError`."""
    if isinstance(data, str):
        text = str.__str__(data)
    else:
        raw = memoryview(data).tobytes()
        try:
            text = raw.decode(json.detect_encoding(raw))
        except UnicodeDecodeError:
            _refuse("the patch text is not JSON: it is not UTF-8, UTF-16 or UTF-32")
    if not text.isascii() and _SURROGATE(text):
        raise make_error("the patch holds a lone surrogate, which is not text", "encoding")
    most = limits.input_size
    if most is not None and _size(text) > most:
        _refuse(f"the patch text is longer than {most} bytes (input_size)", "limit")
    return _parse(text.removeprefix("\ufeff"), limits)


def _size(text: str) -> int:
    return len(text) if text.isascii() else len(text.encode("utf-8", "surrogatepass"))


def _parse(text: str, limits: Limits) -> Any:
    depth, scalar_size = limits.depth, limits.scalar_size

    def string(at: int) -> tuple[str, int]:
        try:
            value, end = scanstring(text, at + 1)
        except json.JSONDecodeError as exc:
            _bad(text, exc.pos, exc.msg)
        if scalar_size is not None and _size(value) > scalar_size:
            _refuse(f"a string is longer than {scalar_size} bytes (scalar_size)", "limit")
        return value, end

    def member(at: int) -> tuple[str, int]:
        if text[at : at + 1] != '"':
            _bad(text, at, "expected a member name in double quotes")
        name, at = string(at)
        at = _skip(text, at)
        if text[at : at + 1] != ":":
            _bad(text, at, "expected ':'")
        return name, _skip(text, at + 1)

    # The open collections, each with the name its next value goes under (None in an array).
    stack: list[list[Any]] = []
    at = _skip(text, 0)
    while True:
        first = text[at : at + 1]
        value: Any
        if first == '"':
            value, at = string(at)
        elif first == "{" or first == "[":
            if depth is not None and len(stack) >= depth:
                _refuse(f"nested more than {depth} levels deep (depth)", "limit")
            value = {} if first == "{" else []
            at = _skip(text, at + 1)
            if text[at : at + 1] == ("}" if first == "{" else "]"):
                at += 1
            else:
                name = None
                if first == "{":
                    name, at = member(at)
                stack.append([value, name])
                continue
        elif first in _WORDS and text.startswith(_WORDS[first][0], at):
            word, value = _WORDS[first]
            at += len(word)
        else:
            found = _NUMBER(text, at)
            if found is None:
                _bad(text, at, "expected a value")
            value, at = _number(found, limits), found.end()
        # Put the value where it belongs, and close what ends after it.
        while True:
            at = _skip(text, at)
            if not stack:
                if at != len(text):
                    _bad(text, at, "text after the value")
                return value
            box, name = stack[-1]
            if name is None:
                box.append(value)
            elif name in box:
                _refuse(f"the patch text has the member {name[:80]!r} twice")
            else:
                box[name] = value
            mark = text[at : at + 1]
            if mark == ",":
                at = _skip(text, at + 1)
                if name is not None:
                    stack[-1][1], at = member(at)
                break
            if mark != ("]" if name is None else "}"):
                _bad(text, at, "expected ',' or the end of the collection")
            at += 1
            stack.pop()
            value = box


def _number(found: re.Match[str], limits: Limits) -> Any:
    token = found.group()
    most = limits.scalar_size
    if most is not None and len(token) > most:
        _refuse(f"a number is longer than {most} bytes (scalar_size)", "limit")
    if found.group(1) is None and found.group(2) is None:
        digits = limits.int_digits
        if digits is not None and len(token.lstrip("-")) > digits:
            _refuse(f"an integer has more than {digits} digits (int_digits)", "limit")
        try:
            return int(token)
        except ValueError:  # CPython's own cap on digits, which the limits may raise
            return big_int(token)
    return float(token)
