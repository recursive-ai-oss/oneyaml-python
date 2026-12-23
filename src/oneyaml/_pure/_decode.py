"""Turn the bytes of a YAML stream into text (YAML 1.2.2 section 5.2)."""

from __future__ import annotations

import re

from .._errors import make_error
from ._parser import linecol

_BOMS = (
    (b"\xff\xfe\x00\x00", "utf-32-le"),
    (b"\x00\x00\xfe\xff", "utf-32-be"),
    (b"\xef\xbb\xbf", "utf-8"),
    (b"\xff\xfe", "utf-16-le"),
    (b"\xfe\xff", "utf-16-be"),
)
_SURROGATE = re.compile("[\ud800-\udfff]").search


def detect(data: bytes) -> tuple[str, int]:
    """The codec of a stream and the length of its byte order mark."""
    for bom, codec in _BOMS:
        if data.startswith(bom):
            return codec, len(bom)
    # Without a mark, the zero bytes of the first character tell (in the order of the table).
    head = data[:4]
    if len(head) == 4:
        if head[:3] == b"\0\0\0":
            return "utf-32-be", 0
        if head[1:] == b"\0\0\0":
            return "utf-32-le", 0
    if len(head) >= 2:
        if not head[0]:
            return "utf-16-be", 0
        if not head[1]:
            return "utf-16-le", 0
    return "utf-8", 0


def decode(data: bytes | bytearray | memoryview | str) -> str:
    """Decode a stream; a byte order mark is removed. Malformed input raises ``encoding``."""
    if isinstance(data, str):
        # A lone surrogate cannot be written as UTF-8, so the string is not text.
        if not data.isascii() and _SURROGATE(data):
            raise make_error("the string holds a lone surrogate, which is not text", "encoding")
        return data[1:] if data.startswith("\ufeff") else data
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise TypeError(f"YAML input must be bytes or str, not {type(data).__name__}")
    data = bytes(data)
    codec, skip = detect(data)
    body = data[skip:] if skip else data
    try:
        return body.decode(codec)
    except UnicodeDecodeError as exc:
        before = body[: exc.start].decode(codec, errors="ignore")
        line, column = linecol(before, len(before))
        raise make_error(f"invalid {codec} input: {exc.reason}", "encoding", line, column) from None
