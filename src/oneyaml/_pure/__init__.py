"""Pure-Python backend; mirrors the internal surface of the native module."""

from __future__ import annotations

from .._errors import YAMLError
from . import _emit
from ._construct import build as build_parsed
from ._construct import load
from ._construct import parse as parse_stream
from ._decode import decode
from ._emit import dump
from ._events import render
from ._handle import parse
from ._parser import DEFAULT_MAX_DEPTH, TagBudget, parse_events

__all__ = [
    "BACKEND",
    "ENGINE_VERSION",
    "build_parsed",
    "dump",
    "events_text",
    "load",
    "parse",
    "parse_stream",
    "probe",
]

BACKEND = "pure"
ENGINE_VERSION: str | None = None


def probe(data: bytes) -> bool:
    """Check that data is a document this backend accepts; true when it is."""
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


def events_text(data: bytes | str, max_depth: int = DEFAULT_MAX_DEPTH) -> list[str]:
    """The event stream of ``data`` in the yaml-test-suite tree notation.

    Raises ``YAMLError``; its ``events`` holds the lines produced before the error."""
    text = decode(data)
    try:
        # The default byte budget, as the native backend applies here.
        events = parse_events(text, max_depth, TagBudget(10, 64 << 20))
    except YAMLError as exc:
        raw = exc.__dict__.pop("raw_events", None)
        exc._events = render(raw) if raw is not None else []
        raise
    return render(events)


def _dump_path_ops(reset: bool) -> int:
    """Operations on the dump's on-path set since the last reset (a test reads it)."""
    n = _emit.PATH_OPS
    if reset:
        _emit.PATH_OPS = 0
    return n
