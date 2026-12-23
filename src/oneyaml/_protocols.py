"""What a file has to offer: only the method that is called."""

from __future__ import annotations

from typing import Protocol, TypeVar

_Read = TypeVar("_Read", covariant=True)
_Written = TypeVar("_Written", contravariant=True)


class SupportsRead(Protocol[_Read]):
    def read(self) -> _Read: ...


class SupportsWrite(Protocol[_Written]):
    def write(self, data: _Written, /) -> object: ...
