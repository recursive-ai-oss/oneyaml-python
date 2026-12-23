"""``TimeStamp``: a ``datetime`` that remembers how it was written, as ruamel.yaml's does."""

from __future__ import annotations

import datetime
import re
from typing import Any

__all__ = ["TimeStamp"]

# The zone as written at the end of a time: "Z", "-5", "+05:30".
_ZONE = re.compile(r"(?:Z|[-+][0-9]{1,2}(?::[0-9]{2})?)\Z")


class TimeStamp(datetime.datetime):
    """What a round-trip load returns for a date with a time: written back with a space or a
    ``T`` as it was read, and with its zone spelled as it was."""

    __slots__ = ()
    _sep = " "

    def __str__(self) -> str:
        return self.isoformat(self._sep)

    # As in ruamel.yaml, a time computed from another keeps its zone but not the ``T``.
    def __add__(self, other: Any) -> Any:
        return _spaced(datetime.datetime.__add__(self, other))

    __radd__ = __add__

    def __sub__(self, other: Any) -> Any:
        return _spaced(datetime.datetime.__sub__(self, other))


class _WithT(TimeStamp):
    __slots__ = ()
    _sep = "T"


# The same type to a reader; pickle still finds it by its qualified name.
_WithT.__name__ = "TimeStamp"


def _parts(v: datetime.datetime, tzinfo: Any) -> tuple:
    return (v.year, v.month, v.day, v.hour, v.minute, v.second, v.microsecond, tzinfo)


def _spaced(v: Any) -> Any:
    if isinstance(v, _WithT):
        return TimeStamp(*_parts(v, v.tzinfo), fold=v.fold)
    return v


def stamp(value: datetime.datetime, text: str) -> TimeStamp:
    """``value``, as read from ``text``."""
    tzinfo = value.tzinfo
    if tzinfo is not None:
        zone = _ZONE.search(text)
        offset = value.utcoffset()
        if zone is not None and offset is not None:
            tzinfo = datetime.timezone(offset, zone.group())
    cls = _WithT if "T" in text or "t" in text else TimeStamp
    return cls(*_parts(value, tzinfo))


def written(v: datetime.date) -> str:
    """The scalar ruamel.yaml writes for a date or a date with a time."""
    if not isinstance(v, datetime.datetime):
        return v.isoformat()
    if not isinstance(v, TimeStamp):
        return v.isoformat(" ")
    text = v.isoformat(v._sep)
    zone = str(v.tzinfo) if v.tzinfo is not None else ""
    if _ZONE.match(zone) and text[-6] in "+-":
        text = text[:-6] + zone
    return text
