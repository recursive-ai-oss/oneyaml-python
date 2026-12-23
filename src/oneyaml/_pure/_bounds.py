"""The limits an edit is held to: the same ones, measured the same way, as reading a document.

Every change of text goes through one splice, which asks here before it changes anything. The
writer asks too, while it renders, because indentation grows with depth: a small value placed
deep renders to text many times its size.
"""

from __future__ import annotations

from typing import Any

from .._limits import _NONE
from ._edit import Refusal, refuse
from ._tree import K_MAP, K_SCALAR, K_SEQ


def utf8_len(s: str) -> int:
    return len(s) if s.isascii() else len(s.encode("utf-8", "surrogatepass"))


class Bounds:
    """The limits of one stream while one edit of it runs. ``size`` is the stream's length in
    UTF-8 bytes, kept as the edit changes it."""

    __slots__ = ("depth", "max_size", "scalar", "size")

    def __init__(self, depth: int, max_size: int, scalar: int, size: int) -> None:
        self.depth = depth
        self.max_size = max_size
        self.scalar = scalar
        self.size = size

    @classmethod
    def of(cls, parsed: Any) -> Bounds | None:
        """The bounds of edits to a parsed stream; None when nothing bounds them."""
        t = parsed.limits._native
        depth, max_size, scalar = t[0], t[5], t[6]
        if max_size >= _NONE:
            if scalar >= _NONE:
                # The usual limits, a depth alone: nothing changes as the edit goes, so one
                # object serves every edit.
                if depth >= _NONE:
                    return None
                bounds = _BY_DEPTH.get(depth)
                if bounds is None:
                    bounds = _BY_DEPTH[depth] = cls(depth, max_size, scalar, 0)
                return bounds
            return cls(depth, max_size, scalar, 0)
        # A byte order mark counts, as the character it is.
        size = 3 if parsed.bom else 0
        docs = parsed.docs
        size += sum(utf8_len(d.text) for d in docs) if docs else utf8_len(parsed.tail)
        return cls(depth, max_size, scalar, size)

    def resize(self, old: str, new: str) -> int:
        """The stream's length with ``old`` replaced by ``new``; refused when that grows it
        past the limit."""
        grown = utf8_len(new) - utf8_len(old)
        if grown > 0 and self.size + grown > self.max_size:
            raise self.too_large()
        return self.size + grown

    def too_large(self) -> Refusal:
        return refuse(
            "limit", f"the edited document would be over the limit of {self.max_size} bytes"
        )

    def room(self, gone: str) -> int | None:
        """The most characters new text in place of ``gone`` may hold; None for no limit."""
        if self.max_size >= _NONE:
            return None
        return max(self.max_size - self.size, 0) + utf8_len(gone)

    def fits(self, new: str, gone: str) -> None:
        """Refuse rendered text that is already too large, before it is read back."""
        room = self.room(gone)
        if room is not None and len(new) > room:
            raise self.too_large()

    def splice(self, text: str, a: int, b: int, new: str, rows: Any, anc: list[int]) -> None:
        """Check one change before it is made: ``text[a:b]`` becomes ``new``, whose nodes are
        ``rows`` (None: nothing but text goes) inside the collections ``anc``."""
        if rows is not None and (self.scalar < _NONE or len(anc) + len(rows.kind) > self.depth):
            self._check_rows(rows, len(anc))
        if self.max_size < _NONE:
            self.size = self.resize(text[a:b], new)

    def _check_rows(self, rows: Any, above: int) -> None:
        kind = rows.kind
        if above + len(kind) > self.depth:
            ends: list[int] = []  # where the open collections end
            sz = rows.sz
            for i, k in enumerate(kind):
                while ends and ends[-1] <= i:
                    ends.pop()
                if k in (K_MAP, K_SEQ):
                    ends.append(i + sz[i])
                    if above + len(ends) > self.depth:
                        raise refuse(
                            "limit",
                            f"the edited document would nest deeper than the limit of {self.depth}",
                        )
        cap = self.scalar
        if cap >= _NONE:
            return
        for k, val, tag in zip(kind, rows.val, rows.tag, strict=True):
            if (k == K_SCALAR and _longer(val, cap)) or (tag is not None and _longer(tag, cap)):
                raise refuse("limit", f"a scalar would be over the limit of {cap} bytes")


def _longer(s: str, cap: int) -> bool:
    return len(s) > cap or (len(s) * 4 > cap and utf8_len(s) > cap)


_BY_DEPTH: dict[int, Bounds] = {}
